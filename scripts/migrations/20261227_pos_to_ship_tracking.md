# Shopee MY To Ship tracking migration

Run `20261227_pos_to_ship_tracking_up.sql` once in the verified application schema before enabling the updated app. Use the normal deployment approval and a database role authorized to create objects in that schema. Pause application writers for cutover and set the migration session's search path explicitly. The script creates five empty tables, their constraints and indexes, and triggers that reject updates or deletes to confirmed exports and allocations. It does not read, alter or backfill Full Order, Statement or Analysis data.

Use the regular **Data Import → Shopee MY → Full Order Import** workflow for all workbooks. A validated upload registers every To Ship observation, including historical observations in a workbook already present in Current. Committing a mixed workbook preserves any later Current status and commits valid unrelated rows in the same transaction. Re-uploading the exact workbook after its tracking receipt exists is a no-op. Tracking starts with orders observed in validated workbooks. There is no scan to register other orders already in Current.

For Shopee MY, repeated item lines retain their quantities when the workbook declares a consistent order quantity that matches the sum of the lines. Conflicting quantities or repeated lines without reliable quantity evidence stay in review. Product Subtotal remains the sales amount. Date-only event evidence is stored separately from timestamps. Incomplete lifecycle evidence holds the affected order without advancing Current, and a corrected workbook can resolve that hold.

Current-order exports are available under **Consolidated Product Summary → Shopee MY → Order Created Date**. This flow uses order-level allocation. The upper Product Summary date range selects ordinary eligible orders for a current-period JSON and Compact Barcode PDF batch. The lower To Ship table covers all dates and has its own JSON export for explicitly selected eligible tracked orders. Confirm each batch separately for POS entry. An order in tracking, in review or already allocated cannot enter the ordinary rows. Ordinary orders dated through 25 Dec 2026 remain protected from reallocation. The cutoff does not restrict tracking. A tracked order through that date needs separate cutover approval before it can be selected and confirmed. A confirmed date range containing ordinary sales is treated as closed for later first-observed shipments. Review holds stay visible. The feature has no release, automatic bill reversal or POS-posting confirmation.

## Historical cutover approval

1. Before enabling historical selection, verify the two exact lists using read-only sources on the server. Key both sets by `(market, order_id)`. Confirm that the 109 verified-unposted orders and the 415 already-entered orders have zero intersection. Use the historical counts and amounts as reconciliation controls. Resolve any overlap or missing identity before activation.
2. Reconcile the 109 against subsequent ZEONIQ postings and remove any order already posted. Hold any real export batch with an overlap against actual postings. Export History records generated files. Verify actual posting separately.
3. Provision the remaining exact IDs in a private UTF-8 JSON file managed by authorized deployment operators. Point `INVOICEGATHER_POS_CUTOVER_ALLOWLIST_PATH` to its absolute path on each app worker. Keep the file outside Git and shared workspaces. Use this shape with the approved IDs in `order_ids`. An empty list holds every historical order.

   ```json
   {"version":1,"market":"shopee_my","verified":true,"order_ids":[]}
   ```

   Set `verified` to `true` only after completing the checks above. Missing, malformed or unverified approval holds pre-cutoff and cutoff-day tracked orders for review. Tracking and newer imports and exports continue. The app reads the file when building the selection and again inside the export confirmation transaction. Pause confirmations across workers when changing the approval file, publish the replacement atomically, then resume. Remove subsequently posted IDs before resuming.


Export History supplies both originally generated files by batch. Keep the ledger, files and private cutover approval when rolling back the app. If an older build is temporarily restored, keep its Shopee MY Order Created export out of POS operations if it cannot enforce the existing allocation ledger and historical approval. Preserve the new schema and database backups. Restore normal export from a build that honors the existing allocations. Dropping these tables after use would destroy allocation and export history.

For local PostgreSQL verification, run `tests/test_pos_to_ship_tracking.py` with `INVOICEGATHER_POS_TEST_POSTGRES` pointed at a disposable loopback PostgreSQL instance using the synthetic `invoicegather_fixture` user. The test fixture creates and removes its own schema, uses only synthetic workbooks and never runs the migration against the existing application tables.
