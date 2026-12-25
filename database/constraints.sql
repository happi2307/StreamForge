-- StreamForge Phase 5 — data-integrity constraints.
--
-- Primary keys, the sales business-key uniqueness, and the batch status check
-- are declared inline in schema.sql. This file adds the remaining integrity
-- rules and the foreign key between the sales fact and its customer.
--
-- Guarded with DO blocks so re-running is a no-op (ADD CONSTRAINT is not
-- idempotent on its own in PostgreSQL).

-- Negative amounts are refunds and are valid at every stage, so drop the checks
-- that earlier versions of this file created.
ALTER TABLE analytics.customers DROP CONSTRAINT IF EXISTS customers_sales_nonnegative;
ALTER TABLE analytics.sales DROP CONSTRAINT IF EXISTS sales_amount_nonnegative;

-- Referential integrity: every sale belongs to a known customer.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'sales_customer_fk'
    ) THEN
        ALTER TABLE analytics.sales
            ADD CONSTRAINT sales_customer_fk
            FOREIGN KEY (customer_id) REFERENCES analytics.customers (customer_id);
    END IF;
END $$;
