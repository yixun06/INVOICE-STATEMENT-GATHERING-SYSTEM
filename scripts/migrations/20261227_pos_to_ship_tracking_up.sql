BEGIN;

CREATE TABLE pos_to_ship_imports (
    market varchar(64) NOT NULL CHECK (market = 'shopee_my'),
    workbook_sha256 varchar(64) NOT NULL CHECK (length(workbook_sha256) = 64),
    filename text NOT NULL,
    actor text NOT NULL,
    committed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (market, workbook_sha256)
);

CREATE TABLE pos_to_ship_order_tracking (
    market varchar(64) NOT NULL,
    order_id varchar(128) NOT NULL,
    order_created_date date NOT NULL,
    registered_workbook_sha256 varchar(64) NOT NULL,
    PRIMARY KEY (market, order_id),
    FOREIGN KEY (market, registered_workbook_sha256)
        REFERENCES pos_to_ship_imports (market, workbook_sha256)
);

CREATE TABLE pos_to_ship_order_observations (
    observation_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    market varchar(64) NOT NULL,
    order_id varchar(128) NOT NULL,
    workbook_sha256 varchar(64) NOT NULL,
    origin text NOT NULL CHECK (origin IN ('WORKBOOK', 'CURRENT_BEFORE_SYNC')),
    order_created_date date NOT NULL,
    raw_status text NOT NULL,
    canonical_status text NOT NULL,
    decision text NOT NULL CHECK (decision IN ('ACCEPTED', 'STALE', 'REVIEW', 'LATE')),
    reason text,
    order_paid_at timestamp,
    shipped_at timestamp,
    delivered_at timestamp,
    completed_at timestamp,
    cancelled_at timestamp,
    quantity bigint NOT NULL CHECK (quantity > 0),
    sales_amount numeric(18,2) NOT NULL,
    item_facts_sha256 varchar(64) NOT NULL,
    current_snapshot_hash varchar(128),
    source_rows jsonb NOT NULL,
    refund_signals jsonb NOT NULL,
    evidence_metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (market, order_id, workbook_sha256, origin),
    FOREIGN KEY (market, workbook_sha256) REFERENCES pos_to_ship_imports (market, workbook_sha256)
);
CREATE INDEX pos_to_ship_observations_order
    ON pos_to_ship_order_observations (market, order_id, observation_id DESC);

CREATE TABLE pos_export_batches (
    batch_id uuid PRIMARY KEY,
    market varchar(64) NOT NULL CHECK (market = 'shopee_my'),
    request_id uuid NOT NULL,
    fingerprint varchar(64) NOT NULL,
    actor text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    date_type text NOT NULL CHECK (date_type = 'Order Created Date'),
    from_date date,
    to_date date,
    currency varchar(3) NOT NULL CHECK (currency = 'MYR'),
    pos_customer text NOT NULL CHECK (pos_customer = 'jh02-shopee'),
    base_quantity bigint NOT NULL CHECK (base_quantity >= 0),
    base_amount numeric(18,2) NOT NULL,
    selected_quantity bigint NOT NULL CHECK (selected_quantity >= 0),
    selected_amount numeric(18,2) NOT NULL,
    snapshot_version integer NOT NULL,
    report_snapshot jsonb NOT NULL,
    json_file bytea NOT NULL CHECK (octet_length(json_file) > 0),
    pdf_file bytea NOT NULL CHECK (octet_length(pdf_file) > 0),
    CHECK ((from_date IS NULL AND to_date IS NULL)
        OR (from_date IS NOT NULL AND to_date IS NOT NULL AND from_date <= to_date)),
    CHECK (base_quantity + selected_quantity > 0),
    UNIQUE (market, request_id),
    UNIQUE (batch_id, market)
);

CREATE TABLE pos_export_batch_orders (
    market varchar(64) NOT NULL,
    order_id varchar(128) NOT NULL,
    batch_id uuid NOT NULL,
    selected boolean NOT NULL,
    order_created_date date NOT NULL,
    quantity bigint NOT NULL CHECK (quantity > 0),
    sales_amount numeric(18,2) NOT NULL,
    PRIMARY KEY (market, order_id),
    FOREIGN KEY (batch_id, market) REFERENCES pos_export_batches (batch_id, market)
);
CREATE INDEX pos_export_batch_orders_batch ON pos_export_batch_orders (batch_id);

CREATE FUNCTION pos_reject_export_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Confirmed POS exports and order allocations are immutable';
END;
$$;
CREATE TRIGGER pos_export_batches_immutable
    BEFORE UPDATE OR DELETE ON pos_export_batches
    FOR EACH ROW EXECUTE FUNCTION pos_reject_export_mutation();
CREATE TRIGGER pos_export_batch_orders_immutable
    BEFORE UPDATE OR DELETE ON pos_export_batch_orders
    FOR EACH ROW EXECUTE FUNCTION pos_reject_export_mutation();

COMMIT;
