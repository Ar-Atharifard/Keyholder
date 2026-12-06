# Purchases, payments and referral gifts

The administrator ledger belongs to Keyholder. Marzban remains authoritative for
service status, expiry, quota and selected inbounds. Recording a purchase, confirmed
payment or delivered gift by itself has no effect on the panel. An explicitly
confirmed new sale can also provision the customer account.

The command examples below use the separate public `keyholder-admin` client.
Install/configure that client and a compatible server dispatcher first; the backend
package does not provide these shell commands.

## Sell a new subscription

After verifying the transfer in your bank history, run `keyholder sale new` in
an interactive terminal or send `/sale new` in the private administrator bot.
Both collect the username, quota, duration, price and receiving-account alias.
The price is in toman by default. Review the summary and confirm once. For a
scripted sale, supply the same values explicitly:

```sh
keyholder sale new alice --quota 20 --days 30 --amount 100000 \
  --receiving-account bank --reference BANK_REFERENCE --confirm
```

The one-message bot form is
`/sale new alice quota=20 days=30 amount=100000 receiving_account=bank reference=BANK_REFERENCE`.
The bot asks for one confirmation. Optional inputs include the bank reference
and the referring customer. The scripted form can also supply the customer's
display name, contacts, and inbounds. Use `--received` (or `received=` in the bot)
if the verified amount differs from the price. Full payment is required before
this flow creates a **new** panel account. Excess funds stay unallocated.

Keyholder records the purchase, bank payment and allocation together before
provisioning the panel account. After activation, it returns the stable link.
The CLI shows it on a private terminal or saves it via `--save-link NEW_FILE`.
Use an unused username. If the panel already has the username, the sale stays
pending and the existing account is never adopted by this operation.

Keep the sale ID. If activation is pending, use `keyholder sale resume SALE_ID`
or `/sale resume SALE_ID`. Retry delivery with this ID even after a lost response.
Use `sale list` or `/sale list` to find a recent sale. Use the same `--key`
(`key=` in Telegram) and inputs if the first request may never have arrived.
A marked panel account can be recognized after a lost response, so retrying
does not reapply quota or restart expiry. Attach a receipt with `keyholder sale receipt SALE_ID ./receipt.png` or send
`/sale receipt SALE_ID` and then the image.

For existing customers, `sale record` combines purchase, verified payment and
allocation in one confirmation. It accepts partial payment and leaves the
remaining balance open. Apply the agreed renewal separately with `user update`.
The lower-level commands below are useful for pending or split payments,
corrections, and historical records.

## Record a purchase and payment

Run `keyholder help RESOURCE ACTION` for complete flags. Existing customer selectors
work: UUID, username, exact display name, phone or Telegram. Financial history uses
the customer UUID and survives panel remapping, revocation and token rotation.

```sh
keyholder purchase create alice --description '30 days / 20 GB' --amount 100000 --unit toman --quota-bytes 20000000000 --duration-days 30
keyholder payment create alice --amount 1000000 --receiving-account personal --reference BANK_REFERENCE
keyholder payment show PAYMENT_UUID
keyholder payment confirm PAYMENT_UUID --reason 'Verified in bank transaction history' --confirm
keyholder payment allocate PAYMENT_UUID --purchase-id PURCHASE_UUID --amount 1000000 --confirm
keyholder billing balances alice
```

Amounts are exact decimal text. The default currency is IRR (whole rial); explicit
`toman` input multiplies by ten. Purchases can also be priced in USDT (six decimal
places) or LTC (eight), but crypto receipt workflows and exchange-rate conversion
are deferred. Balances never combine currencies. Quota/duration describe the agreed
purchase; they are not copied from the panel or automatically enforced there.

Payments start pending. Verify funds in the bank before confirming. A screenshot
alone is not confirmation. Receiving-account aliases must consistently identify the
same account: references are unique within that alias among non-voided entries. An explicit void
allows a corrected replacement while retaining the original entry and audit.
Equal customer/account/amount/timestamp entries are flagged as possible duplicates,
not automatically rejected. No banking credentials or full card numbers are needed.

Partial payments and one payment covering several purchases are supported for the
same customer and currency. Outstanding purchases and unallocated confirmed funds
are reported separately. Cancel a purchase only after reversing its allocations.
Refunds require released allocations when the remaining funds would otherwise be
insufficient. `payment unallocate ALLOCATION_UUID`, `payment refund`, `payment void`
and `purchase cancel` require a reason and `--confirm`. Void reverses allocations;
it is an erroneous-entry correction, while refund records returned money.

Every financial mutation uses a persisted retry key. The CLI prints its generated
key before sending; save it and repeat `--key SAME_KEY` after an uncertain response.
Use identical explicit timestamps/options on retries. Never invent a new key until
you have inspected state. `/admin/billing/actions` and `billing actions` preserve
requests, reasons and original results. Confirmed records have no destructive edit
or delete operation; correct mistakes through reversals and replacement entries.

## Referrals and delivered gifts

```sh
keyholder referral create friend --referrer alice
keyholder referral list --customer alice --state eligible
keyholder gift create --referrer alice --description 'Delivered 10 GB' --referral-ids REFERRAL_1 REFERRAL_2 REFERRAL_3 --confirm
keyholder gift list --customer alice
```

One existing customer can recommend another once; self-referrals and cycles are
rejected. Eligibility starts with the first positive confirmed payment, including
payments recorded before attribution. Renewals add no credit. `--since` (inclusive)
and `--until` (exclusive) filter introduction timestamps with explicit timezones.
Select exactly the referrals covered by a gift. If three are considered now and two
arrive later, only the two remain eligible. Calendar boundaries do not reset state.

A full refund removes an unconsidered referral's eligibility. Previously delivered
gifts remain recorded and show changed qualification. `gift reverse GIFT_UUID
--reason ... --confirm` corrects the gift entry and releases its referrals; it does
not revoke a real-world gift or undo a panel change. Reversed gift history remains.

## Receipt images

```sh
keyholder receipt upload PAYMENT_UUID ./receipt.png
keyholder receipt list PAYMENT_UUID
keyholder receipt download RECEIPT_UUID --output ./private-receipt.png
keyholder receipt keep RECEIPT_UUID --reason 'Open dispute' --confirm
keyholder receipt release RECEIPT_UUID --reason 'Resolved' --confirm
```

The private management bot has `/billinghelp`. Ledger commands use the same resource
and action names with `key=value` options; mutations are previewed before `/confirm
CODE`. `/receipt upload PAYMENT_UUID` starts a five-minute image session. Send a
JPEG/PNG photo or document up to 5 MiB; a document preserves the original bytes.
Retrieve original images through the SSH CLI. Telegram retains its own chat copies;
B2 expiration does not delete them. The bot is administrator-only, not customer intake.

Images are optional, private and content-validated. SQL stores metadata and a hash,
not image bytes. Failed uploads do not lose payment records. Retry uncertain uploads
with the same key to reconcile an already-stored version. Downloads verify content
against its recorded checksum. Missing images do not alter account/payment state.

## Storage budgets and retention

SQLite and PostgreSQL both serialize the short transactions that update ledger
and storage invariants. Receipt network I/O runs outside those transactions.

Defaults use decimal GB: 2 GB receipt bucket, 6 GB recovery bucket and 2 GB temporary
headroom under a 10 GB total. Backed-up receipt images count again in recovery;
restic deduplication is not assumed when admitting uploads. Other B2 storage must
be counted in `STORAGE_OTHER_BYTES`; these limits coordinate managed writers, not
unrelated clients. A provider spending cap is a separate safeguard.

Set `KEYHOLDER_STORAGE_ENABLED=true` and configure a dedicated private receipt
bucket with its own restricted S3 read/write/list/delete key and HTTPS endpoint.
Enable bucket versioning where required by the S3 provider; Backblaze B2 stores
versions natively. Never share the restic key or use a public bucket. Uploads request
AES256 encryption at rest. Keep secrets only on the foreign host and in protected
recovery material; object names/metadata contain opaque identities, not customer data.

Usage counts all stored versions, delete markers and unfinished upload parts.
Measurements expire after 24 hours by default. Reservations remain after uncertain
writes until a measured retry or explicit reconciliation proves what was stored.
A crashed receipt operation leaves `receipt-io` visible in `storage reservations`;
verify no operation is running before releasing it with a reason. Do not clear
reservations simply because an upload timed out.

Unprotected images expire at 180 days. Capacity cleanup may remove the oldest sooner,
but protects images younger than 30 days and images marked `keep`. Abandoned failed
uploads are eligible after one day. Payment/referral records and image tombstones
remain. Old encrypted backup copies expire with restic snapshots, not live images.

```sh
keyholder storage status
keyholder storage reconcile
keyholder storage cleanup
keyholder storage cleanup --pressure
# Review both previews before enabling automatic deletion or executing cleanup:
keyholder storage cleanup --execute --confirm
```

Explicit cleanup executes only on the configured receipt bucket. Automatic cleanup
requires `KEYHOLDER_STORAGE_CLEANUP_ENABLED=true` after review. At capacity, it tries
to reach 80% usage before reserving a new image; if protections prevent room, the
image is refused while payment entry remains available. Data is not credited as
reclaimed until version deletion is verified. Cleanup never deletes financial rows.

## Recovery integration

Capture the database, token encryption key and available encrypted receipt objects
as one consistent recovery point. Use the storage API reservations to coordinate
receipt changes with external backup capture. Client packages and operational
recovery implementation have separate releases.

## Customer Telegram checkout

The owner registers or attaches the account in the usual way and issues a
one-use, 30-minute invite with `keyholder checkout invite CUSTOMER` or
`/checkout invite CUSTOMER`. Customers keep their subscription URL as their
private account reference. Manual registration and payments remain available.

English and Persian screens share one editable Telegram message. Customers can
go back, copy the card and amount, or check their order status. The price and
quota are for 30 days. When the customer chooses card transfer, Keyholder
assigns and displays an exact amount in toman and rial. The assigned amount is
below the quoted price by up to 999 toman and at most 1%.

An invoice is payable for one hour. The amount is reserved for that receiving
account across all quota prices until 24 hours after expiry, including approved
and cancelled invoices. Existing invoices keep their amount. When a price band
has no free amount, checkout declines to issue an invoice. The receiving
account alias must continue to identify the same payout card while its invoices
can be paid or reconciled.

The owner receives the exact amount, receiving account, and payment window in
the private management bot. The customer can tap **I transferred** to flag the
invoice for review. Match one incoming transfer against the displayed details
in the bank history, then tap **Approve payment**. The approval button expires
before the amount can be reused. Keyholder records the owner confirmation and
its time. Use `keyholder checkout approve` for explicit bank details when
reconciling an older invoice manually.

Amount matching identifies an invoice. It cannot establish who sent the money.
If more than one transfer matches, if an unrelated transfer may match, or if
the amount or timestamp falls outside the invoice terms, review it manually.
Use the stored order and the bank transaction details to reconcile late or
cancelled invoices privately. Record the bank reference for manual reconciliation.

An approval records the exact verified amount and applies one renewal. For an
active plan, unused quota carries over and expiry is at least 30 days from
approval. An expired plan starts with the purchased allowance. A retry uses the
same bank details and absolute Marzban target. The customer's screen shows
success once the panel confirms. Disabled, unlimited, and scheduled-reset
accounts require manual handling.

Store checkout prices, card details, and a distinct `KEYHOLDER_CHECKOUT_KEY` in
private Core configuration. The customer bot uses that key on loopback.
Set `KEYHOLDER_MANAGEMENT_CHECKOUT=true` for owner notices and use a separate
customer Telegram token. Keep capturing the financial database offsite.

## Self-service Telegram shop

Set `KEYHOLDER_CHECKOUT_SHOP_PLANS` to offer fixed 30-day plans, for example
`{"10":80000}` for 10 GB at 80,000 toman. Add approved prices for 15, 20, 30,
50, 70, and 100 GB to make those plans available. New customers can buy with
their Telegram numeric ID and a chosen service username. Existing customers can
link their previous subscriptions with an owner-issued invitation.

Each customer can own several subscriptions. Keyholder reserves a generated
username and stores a quote before sending bank details. It creates a paid
service account and ledger entries only after the owner verifies the transfer.
Renewals preserve the subscription URL and add purchased quota to any usable
remaining quota. A 1 GB, 24-hour trial is available once per Telegram account.

The introductory discount defaults to 30% on the first new paid service.
Additional percentage codes apply to the discounted subtotal. Use
`checkout promo CODE PERCENT`, `checkout promos`, and
`checkout promo-disable CODE` in the CLI or Telegram management bot.
Referral balances count 10% of each referred customer's net confirmed bank
payment, after refunds. The wallet screen displays accrued credit.

Customers submit receipt text, a Telegram photo, or a PNG/JPEG under 3 MB. A
photo is relayed to the private owner chat through Telegram. The order stores a
receipt fingerprint to prevent exact resubmissions. Match each approval to a
distinct credited bank transfer, since separate receipts can depict the same
deposit. A retry of an approved order resumes delivery without taking payment
again. The shop does not archive receipt images in B2.
