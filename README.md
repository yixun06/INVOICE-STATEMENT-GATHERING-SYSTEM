# InvoiceGather · Production v1.0

InvoiceGather is a Streamlit-based **reconciliation and evidence system** for
Shopee, Lazada, and ZENXIN source documents. It validates Invoice-derived
business data, persists that data as the operational **Zenxin DB**, and
reconciles Shopee Weekly Statements against it. It is not a general ledger,
credit-note engine, or a workflow that requires a separate ERP/warehouse
database.

## Release control

The user-visible application release is **Production v1.0**, defined in
`src/invoice_app/config.py`. A formal release is published only after the
approved local regression, PR CI and review pass. Tag and record the exact
approved Main commit as `v1.0` at publication; verify the deployed revision
before reporting completion. Existing database schema, migration and export
contract versions are independent of the application release and are not renamed.

Shopee MY POS exports split ordinary date-filtered shipped orders from
all-date Pending Shipment Tracking. Once valid prior Unpaid or To Ship evidence
is recorded, the order belongs permanently to the tracking workflow, not the
ordinary report. Only shipped tracked orders can be allocated to a new immutable
export batch; historical orders still require the existing verified unposted
allowlist. Cancellations do not generate a new POS sales export or automatic
reversal. Analysis excludes Unpaid, To Ship and Cancelled from Order Created
sales; authoritative released Statement evidence remains in Payout Date
reconciliation even if an order later cancels.

## Features

- Username/password login with salted PBKDF2 hashing
- Mixed-platform PDF upload and batch processing
- Platform detection via positive anchors
- Dedicated parser modules for Shopee, Lazada and ZENXIN
- Two-layer data model: Order-level finance + Product-level details
- Overall dashboard based on Order-level totals and Product-level quantities
- Shopee / Lazada / ZENXIN independent tabs with platform-specific columns
- Platform-level Excel export with `Summary`, `Orders`, and `Products` sheets
- Batch-specific archive storage and review handling
- Shopee Weekly Statement native-XLSX ingestion, native Summary and
  financial-component evidence, Reconciliation, guarded Commit, and
  readback verification
- Committed-period Weekly Billing Product Summary and Financial Summary preview,
  with one two-sheet Excel export

## Current Shopee reconciliation model

```text
Invoice PDF → Validate → Commit Zenxin DB
Shopee Statement → Upload → Reconcile → Review → guarded Commit → Readback

Weekly Billing Product Summary → Finance testing
Later: Statement Financial Summary → Analysis
```

Reconciliation keeps product identity, merchandise value, final seller
settlement, and item allocation distinct:

- Identity scope: `ITEM`, `GROUP`, or `UNRESOLVED`.
- `GROUP` proves a complete compatible product group but not an individual
  Statement-row-to-Invoice-item allocation. It is valid reconciliation, but
  `matched_item_index` and Invoice-item Statement amounts remain blank.
- Settlement basis: `EXACT`, `EXPLAINED`, or `NONE`. Both `EXACT` and
  `EXPLAINED` reconcile final seller settlement; `NONE` blocks Commit.
- RM0.02 is the per-order tolerance. Missing money is never zero and residuals
  cannot be cancelled across orders.
- Statement financial components explain legitimate differences. Adjustments
  are separate events and never rewrite original Invoice Income, Final Amount,
  or Refund.

The real Streamlit Validate path is integrated with reconciliation. Statement Commit
fresh-reads Invoice data and Product Master under the shared commit lock,
reruns reconciliation, compares the reviewed evidence fingerprint, makes one atomic Google
Sheets write, and verifies the result by readback. If the evidence is stale,
it makes zero writes and requires a new review.

The Golden acceptance benchmark (2026-08-31 to 2026-09-06) is test evidence,
not hard-coded production logic: 296 orders, 442 Statement SKU rows, 396
relationship-level `ITEM` and 46 `GROUP` identities, 296/296 merchandise
reconciled, 138 `EXACT`, 158 `EXPLAINED`, 0 `NONE`, and RM0.00 unexplained
residual. Statement quantity is not present in the authoritative source, so
no quantity-match claim is made.

## Consolidated Product Summary: Agent-ready JSON (schema 2)

The JSON and Compact Barcode PDF share the same filtered report and row order.
For weekly POS entry, Shopee MY/SG include committed To Ship orders and exclude
only cancellations. The JSON remains read-only; it does not post sales.

- `pos_customer` is fixed to `jh02-shopee` for Shopee MY. For an unconfirmed
  market it is null: stop before any POS entry until the correct customer
  is confirmed. Verify the selected customer code before entering sales.
- Source report fields, including Decimal-string money, quantities, barcodes,
  mappings, flags and component allocations, remain intact.
- `report_id` identifies the exact report snapshot (SHA-256 of its shared
  report facts and filter scope). Checkpoint using `report_id + row_id`;
  reconcile existing POS records before retrying or changing date ranges.
- `execution_summary` contains exact fiscal totals, report quantity, known
  physical quantity and review counts. Total physical quantity is null
  when any row's scan quantity is unproven.
- Each row's `execution` supplies a mode, review reasons, flags, scan quantity
  and entries. Entries give explicit Barcode/NAV lookup options, actual
  physical quantity, expected amount and exact mathematical proposed pricing.
  Source manual codes remain evidence, not guessed lookup identifiers.
- Normal entry: quantity × unit price − total line discount = expected amount.
  Negative source discount: exact override price × quantity, with zero further
  discount. A non-cent or non-reconciling candidate is not executable.
- Bundles retain the shared PDF's component allocations and price-review gate.
  Never use a bundle parent's NAV for its physical components. Each component
  is entered once, after review, and the component net amounts must sum to the
  source row total. Do not merge rows simply because barcodes match.
- Review rows remain in the report and grand totals. Resolve before entry;
  verify actual POS product, quantities and net amounts to the cent and record
  observed checkpoints externally. Explicit authorization is required before
  posting; the file cannot grant it.

The file uses a compact header and one JSON object per product line, suitable
for agent reading in chunks. It is still valid JSON with all schema-1 report
fields preserved; schema version 2 adds execution metadata.

## Quick start

1. Create a virtual environment.
2. Install dependencies:

   ```powershell
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

3. Start the app:

   ```powershell
   .\.venv\Scripts\python.exe -m streamlit run app.py
   ```



## Notes

- The first version is intentionally rule-based and does not use AI extraction.
- Archived PDF files are stored in the `archive/<batch_id>/` folder.
- After processing, additional PDF uploads are appended to the active batch; use **Clear current batch** to start a new one.
- Duplicate checks use `(Platform, Order ID)`.
- Manual review is generated only for non-deterministic or failed parsing cases.
- Manual review items are exported in a separate review report.
- Google Sheets UAT schemas are locked at 44 `Invoice_Orders`, 22
  `Invoice_Items`, 40 `Statement_Data`, 17
  `Statement_Financial_Components`, and 14 `Statement_Summary` columns.
  `Statement_Summary` preserves one native Shopee Summary line per row; it is
  source evidence, not a Billing calculation. Do not change schemas or
  business rules merely to make a reconciliation pass.
- Weekly Billing reads Product Summary and native Financial Summary from the
  same committed Statement batch. Financial Summary displays persisted
  `Statement_Summary` evidence; ORDER-level
  `Statement_Financial_Components` are controls only. Its one Excel workbook
  contains `Product Summary` and `Financial Summary` sheets. UOM and Dis%
  remain blank until authoritative rules exist. Bank-receipt reconciliation,
  automatic CN/accounting normalization, and final underpayment classification
  remain deferred.
