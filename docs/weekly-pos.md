# Shopee MY weekly POS

## Enable once

Use one Linux host, one operator and one trusted local filesystem supporting directory flock, atomic rename and fsync. Stop writers during setup. All app workers must have the same INVOICEGATHER_POS_WEEKLY_TRACKING_DIR, an absolute path outside Git and the release, with no symlink components. Use a stable trusted parent and a dedicated service-owned directory (0700) containing only the owner-frozen baseline.json (0600, single link). Never put private files in a checkout. Keep an encrypted offline copy. No database migration is involved.

The expected baseline has schema_version 1, market shopee_my, inclusive from_date and to_date, captured_at, source_commit, evidence, posted, pending and posted_unpaid_exception_ids. The owner-confirmed reconstructed aggregate must tie to posted line amounts. It has no historical bill number. Every posted ID stays excluded, including flagged unpaid exceptions. Never rewrite the baseline or infer a correction from today's status.

For **first activation only**, with the environment set, from the application root as the service user run

```sh
python -c 'from src.invoice_app.services.pos_weekly_store import initialize; initialize()'
```

This creates weekly-ledger.json and binds it to the baseline. Enable the same environment on every worker before restarting. A missing or invalid file blocks tracked MY sync and weekly operations. Never reinitialize a lost ledger or unset the variable to bypass a hold. An intentionally unconfigured installation retains legacy exports including To Ship. Both markets exclude cancellations, Unpaid and To Pay.

## Each week

1. After the last inclusive Malaysia calendar day, validate and sync a fresh complete MY Full Order workbook through Data Import. Include older pending IDs where available. Only the last committed upload supplies membership, including unchanged rows. Verify coverage yourself. A sync timestamp cannot prove workbook coverage or shipment time. Direct DB writes, alternate importers and independent hosts are unsupported.
2. Open Consolidated Product Summary → Shopee MY → Order Created Date → Selected dates → Weekly POS. The first week follows the baseline by one day. Each week spans seven days. Report dates denote the posting week. The audit includes actual order creation dates. Payout and arbitrary MY ranges are reference only.
3. Review eligible, pending, cancelled and held IDs. Missing or waiting orders carry forward. Explicit cancellations close on week close. Conflict, unknown status, refund evidence or a changed creation date require manual review. Past sales are never automatically reversed. The day after the baseline ends is the permanent activation date. Newly discovered orders created from activation through this week's end carry into the open week even after their original week closed. Unknown earlier history stays excluded. Known baseline pending IDs remain tracked.
   In Review corrected order, select a held ID and check the proposed outcome against a fresh corrected export. Confirm explicitly to restore eligibility, pending or cancellation. The journal records the previous reason, source, decision, confirmation and time. Posted or cancelled IDs, unresolved refund, unknown or conflicting evidence and active batches prevent resolution.
4. Check the export filters against the entire displayed period and check older pending IDs, including the missing counts and audit rows. Confirm coverage before preparing, even for an empty week. The timestamp is the first committed capture of these workbook bytes, never an export date. Repeating the same hash can sync Current but cannot refresh its timestamp or qualify it for another week. Older ledgers can recover only hashes retained in receipts, active and latest records.
5. Prepare once and keep the report ID. Finish before another sync. Changed evidence can hold a batch. For zero eligible orders explicitly review and close without a bill.
6. Check POS bills and drafts. If the entire sale already succeeded, go directly to the receipt without downloading again. Otherwise confirm there is no successful bill and reconcile any existing draft before Start or Resume. Each check is recorded. Download the frozen JSON and PDF on that screen. Reopening requires another check. Review component and scan warnings and verify the exact Sales amount.
7. Record the unique POS Bill No and exact expected net and attest that the entire bill succeeded. The atomic receipt keeps the report ID, source reference, item scope, decisions, week and timestamp. It advances the week and consumes only the batch IDs. Each week needs another fresh sync. InvoiceGather does not contact POS or guarantee that external entry happened only once. Previously downloaded copies remain usable.

## Recovery

Back up the whole private directory together while writes are stopped after setup, sync, review resolution, preparation, start or resume and receipt. Protect backups like the original. The ledger includes sensitive order details and active exports. The checksum detects accidental damage. It does not authenticate backups or detect restoration of an older valid pair.

For partial, duplicate or uncertain results use Hold immediately. Incorrect totals, duplicate bill numbers or stale start, resume or receipt actions against the same open report also hold the batch. Stop entry and reconcile manually against POS bills, drafts, report ID and the ledger. There is no automatic unlock or retry. Escalate unresolved holds and reviewed IDs for owner-approved recovery.

If sync stops mid-write, the database may already have committed. Stop writers, preserve the failed directory and inspect DB/current source, last known revision, active report and actual receipts. Restore a verified matching baseline and ledger together to a private directory with original ownership and permissions only after accounting for every later action. Resolve any uncertainty before reopening. Repeat the complete source sync after recovery and verify pending, posted and cancelled scopes. Never clear a sync marker by hand or assume an old backup authorizes another sale.
