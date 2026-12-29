PRAGMA foreign_keys = ON;
CREATE TABLE orders (
    order_ref TEXT PRIMARY KEY, order_no TEXT NOT NULL UNIQUE,
    program_id TEXT NOT NULL, station_id TEXT NOT NULL, session_id TEXT NOT NULL,
    created_at TEXT NOT NULL, order_state TEXT NOT NULL, business_version INTEGER NOT NULL CHECK(business_version>0),
    source TEXT NOT NULL, updated_at TEXT NOT NULL
) STRICT;
CREATE TABLE order_access (
    order_ref TEXT PRIMARY KEY REFERENCES orders, owner_user_id TEXT NOT NULL,
    access_version INTEGER NOT NULL CHECK(access_version>0), visible_fields TEXT NOT NULL CHECK(json_valid(visible_fields)),
    source TEXT NOT NULL, updated_at TEXT NOT NULL
) STRICT;
CREATE TABLE order_items (
    item_ref TEXT PRIMARY KEY, order_ref TEXT NOT NULL REFERENCES orders, tier_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK(quantity>0), ticket_type TEXT,
    face_unit_fen INTEGER CHECK(face_unit_fen>=0), deal_unit_fen INTEGER CHECK(deal_unit_fen>=0),
    allocated_discount_fen INTEGER CHECK(allocated_discount_fen>=0),
    refunded_qty INTEGER CHECK(refunded_qty>=0), pending_refund_qty INTEGER CHECK(pending_refund_qty>=0),
    source TEXT NOT NULL, updated_at TEXT NOT NULL, record_version INTEGER NOT NULL CHECK(record_version>0),
    UNIQUE(order_ref, item_ref)
) STRICT;
CREATE TABLE payments (
    payment_ref TEXT PRIMARY KEY, order_ref TEXT NOT NULL UNIQUE REFERENCES orders,
    payment_state TEXT NOT NULL CHECK(payment_state IN ('PAID','UNPAID')),
    paid_fen INTEGER CHECK(paid_fen IS NULL OR (paid_fen>=0 AND payment_state='PAID')),
    source TEXT NOT NULL, updated_at TEXT NOT NULL, record_version INTEGER NOT NULL CHECK(record_version>0)
) STRICT;
CREATE TABLE issuances (
    issuance_ref TEXT PRIMARY KEY, order_ref TEXT NOT NULL UNIQUE REFERENCES orders,
    issuance_state TEXT NOT NULL CHECK(issuance_state IN ('PROCESSING','ISSUED','FAILED')),
    issued_face_total_fen INTEGER CHECK(issued_face_total_fen IS NULL OR
                                      (issued_face_total_fen>=0 AND issuance_state='ISSUED')),
    source TEXT NOT NULL, updated_at TEXT NOT NULL, record_version INTEGER NOT NULL CHECK(record_version>0)
) STRICT;
CREATE TABLE refunds (
    refund_ref TEXT PRIMARY KEY, order_ref TEXT NOT NULL REFERENCES orders, item_ref TEXT,
    refund_state TEXT CHECK(refund_state IN ('APPLIED','PROCESSING','FAILED','CREDITED')),
    quantity INTEGER CHECK(quantity>0),
    requested_fen INTEGER CHECK(requested_fen>=0), credited_fen INTEGER CHECK(credited_fen>=0),
    credited_at TEXT, credit_source TEXT,
    source TEXT NOT NULL, updated_at TEXT NOT NULL, record_version INTEGER NOT NULL CHECK(record_version>0),
    FOREIGN KEY(order_ref, item_ref) REFERENCES order_items(order_ref, item_ref),
    CHECK(CASE WHEN refund_state='CREDITED'
          THEN credited_at IS NOT NULL AND credited_fen IS NOT NULL AND credit_source IS 'mock_settlement'
          ELSE credited_fen IS NULL AND credit_source IS NULL AND credited_at IS NULL END)
) STRICT;
