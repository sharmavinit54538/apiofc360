"""Import non-mirrored Razorpay transactions with auditable, non-destructive rollback."""
from alembic import op

revision = "20261216100000"
down_revision = "20261215160000"
branch_labels = depends_on = None


def upgrade():
    # Run in a single PostgreSQL transaction with financial writers drained.
    op.execute("""
        LOCK TABLE payment_transactions, subscriptions, billing_payments,
            billing_checkout_sessions, billing_subscriptions IN SHARE ROW EXCLUSIVE MODE
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_billing_payment_order_once ON billing_payments (razorpay_order_id)
        WHERE razorpay_order_id IS NOT NULL AND razorpay_subscription_id IS NULL
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_billing_payment_legacy_once ON billing_payments (legacy_transaction_id)
        WHERE legacy_transaction_id IS NOT NULL
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS billing_import_reports (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(), created_at timestamptz DEFAULT now(),
            report jsonb NOT NULL
        )
    """)
    op.execute("""
        CREATE TEMP TABLE billing_import ON COMMIT DROP AS
        SELECT t.*, p.id AS plan_uuid, p.included_employees, gen_random_uuid() AS checkout_uuid,
            CASE WHEN EXISTS (
              SELECT FROM billing_payments b WHERE b.company_id=t.company_id
              AND b.gateway_mode=t.gateway_mode AND b.amount_paise=t.amount_paise AND b.currency=t.currency
              AND b.razorpay_order_id=t.razorpay_order_id
              AND b.razorpay_payment_id IS NOT DISTINCT FROM t.razorpay_payment_id AND b.status=t.status
            ) THEN 'mirror'
            WHEN EXISTS (
              SELECT FROM billing_payments b WHERE b.legacy_transaction_id=t.id OR b.id=t.id
              OR b.razorpay_order_id=t.razorpay_order_id OR b.razorpay_payment_id=t.razorpay_payment_id
            ) OR EXISTS (SELECT FROM billing_checkout_sessions c WHERE c.company_id=t.company_id
                AND (c.razorpay_order_id=t.razorpay_order_id OR c.checkout_reference=t.checkout_reference))
            THEN 'conflict'
            WHEN t.gateway_mode IS NULL OR t.gateway_mode NOT IN ('test','live')
                OR t.amount_paise <= 0 OR t.currency <> 'INR' OR p.id IS NULL
                OR t.billing_cycle NOT IN ('monthly','annual','yearly')
                OR t.status NOT IN ('CAPTURED','REFUNDED','PENDING','CREATED','AUTHORIZED','FAILED','CANCELLED')
                OR (t.status IN ('CAPTURED','REFUNDED') AND t.razorpay_payment_id IS NULL)
            THEN 'review' ELSE 'import' END AS decision
        FROM payment_transactions t LEFT JOIN billing_plans p
          ON p.legacy_plan_id=t.plan_id AND (t.plan_code IS NULL OR t.plan_code=p.code)
    """)
    op.execute("""
        CREATE TEMP TABLE billing_before ON COMMIT DROP AS
        SELECT count(*) AS n, coalesce(sum(amount_paise),0) AS total FROM billing_payments
    """)
    op.execute("""
        INSERT INTO billing_checkout_sessions (
          id,company_id,user_id,plan_id,gateway_mode,checkout_mode,checkout_reference,
          billing_cycle,employee_count,currency,base_amount_paise,discount_amount_paise,
          taxable_amount_paise,tax_amount_paise,total_amount_paise,pricing_snapshot_json,
          status,razorpay_order_id,expires_at,created_at,updated_at)
        SELECT checkout_uuid,company_id,user_id,plan_uuid,gateway_mode,'order',
          coalesce(checkout_reference,'legacy_'||id::text),
          CASE WHEN billing_cycle='annual' THEN 'yearly' ELSE billing_cycle END,
          coalesce(employee_count,included_employees),currency,
          coalesce(base_amount*100,amount_paise),discount_amount*100,
          amount_paise-tax_amount*100,tax_amount*100,amount_paise,
          json_build_object('legacy_id',id,'plan_name',plan_name,'plan_code',plan_code,
            'billing_cycle',billing_cycle,'employee_count',employee_count,
            'total_amount_paise',amount_paise,'tax_amount_paise',tax_amount*100,
            'taxable_amount_paise',amount_paise-tax_amount*100,
            'base_amount_paise',coalesce(base_amount*100,amount_paise),'discount_amount_paise',discount_amount*100),
          CASE WHEN status IN ('CAPTURED','REFUNDED') THEN 'COMPLETED'
               WHEN status IN ('CANCELLED','FAILED') THEN status ELSE 'PENDING_VERIFICATION' END,
          razorpay_order_id,created_at+interval '30 minutes',created_at,updated_at
        FROM billing_import WHERE decision='import'
    """)
    op.execute("""
        INSERT INTO billing_orders (id,company_id,checkout_session_id,gateway_mode,razorpay_order_id,
            receipt,amount_paise,amount_paid_paise,amount_due_paise,currency,status,created_at,updated_at)
        SELECT id,company_id,checkout_uuid,gateway_mode,razorpay_order_id,coalesce(receipt,'legacy_'||id::text),
            amount_paise,CASE WHEN status IN ('CAPTURED','REFUNDED') THEN amount_paise ELSE 0 END,
            CASE WHEN status IN ('CAPTURED','REFUNDED') THEN 0 ELSE amount_paise END,currency,
            CASE WHEN status IN ('CAPTURED','REFUNDED') THEN 'paid' ELSE 'created' END,created_at,updated_at
        FROM billing_import WHERE decision='import'
    """)
    op.execute("""
        INSERT INTO billing_payments (id,company_id,order_id,checkout_session_id,legacy_transaction_id,
            gateway_mode,razorpay_order_id,razorpay_payment_id,status,amount_paise,refunded_paise,currency,
            method,verified_via,created_at,updated_at)
        SELECT id,company_id,id,checkout_uuid,id,gateway_mode,razorpay_order_id,razorpay_payment_id,
            CASE WHEN status='PENDING' THEN 'CREATED' ELSE status END,amount_paise,
            CASE WHEN status='REFUNDED' THEN amount_paise ELSE 0 END,currency,payment_method,
            'legacy_import',created_at,updated_at
        FROM billing_import WHERE decision='import'
    """)
    # Only one unambiguous paid legacy period may supply a current grant.
    op.execute("""
        WITH matched AS (
            SELECT s.id,s.company_id,s.access_granted_at,s.access_expires_at,t.id payment_id,
                t.plan_uuid,t.gateway_mode,t.billing_cycle,t.employee_count,t.included_employees,
                t.amount_paise,t.currency, count(*) OVER (PARTITION BY s.company_id,t.gateway_mode) candidates
            FROM subscriptions s JOIN billing_import t ON t.company_id=s.company_id
            WHERE t.decision='import' AND t.status='CAPTURED' AND s.access_source='RAZORPAY_PAYMENT'
              AND upper(s.payment_status)='PAID' AND upper(s.access_status)='ACTIVE'
              AND lower(s.plan)=lower(t.plan_name) AND s.access_granted_at IS NOT NULL
              AND s.access_expires_at>s.access_granted_at AND t.employee_count>0
              AND t.created_at BETWEEN s.access_granted_at-interval '1 day' AND s.access_granted_at
              AND NOT EXISTS (SELECT FROM billing_subscriptions b WHERE b.company_id=s.company_id
                    AND b.gateway_mode=t.gateway_mode)
        )
        INSERT INTO billing_subscriptions (id,company_id,plan_id,gateway_mode,billing_mode,status,billing_cycle,
            seat_limit,included_employees,extra_employees,currency,unit_amount_paise,current_period_start,
            current_period_end,next_billing_at,metadata_json)
        SELECT id,company_id,plan_uuid,gateway_mode,'one_time_order',
            CASE WHEN access_expires_at>now() THEN 'ACTIVE' ELSE 'EXPIRED' END,
            CASE WHEN billing_cycle='annual' THEN 'yearly' ELSE billing_cycle END,
            employee_count,included_employees,greatest(0,employee_count-included_employees),currency,
            amount_paise,access_granted_at,access_expires_at,access_expires_at,
            json_build_object('legacy_subscription_id',id,'legacy_payment_id',payment_id)
        FROM matched WHERE candidates=1
    """)
    op.execute("""
        UPDATE billing_payments p SET subscription_id=s.id FROM billing_subscriptions s
        WHERE p.id::text=s.metadata_json->>'legacy_payment_id' AND p.company_id=s.company_id
          AND p.gateway_mode=s.gateway_mode AND p.subscription_id IS NULL
    """)
    op.execute("""
        INSERT INTO billing_import_reports(report)
        SELECT jsonb_build_object('legacy_count',count(*),'legacy_paise',coalesce(sum(amount_paise),0),
          'duplicates',count(*) FILTER (WHERE decision='mirror'),
          'imported',count(*) FILTER (WHERE decision='import'),
          'imported_paise',coalesce(sum(amount_paise) FILTER (WHERE decision='import'),0),
          'before_count',(SELECT n FROM billing_before),'before_paise',(SELECT total FROM billing_before),
          'after_count',(SELECT count(*) FROM billing_payments),
          'after_paise',(SELECT coalesce(sum(amount_paise),0) FROM billing_payments),
          'legacy_subscriptions',(SELECT count(*) FROM subscriptions),
          'linked_subscriptions',(SELECT count(*) FROM billing_subscriptions WHERE metadata_json->>'legacy_subscription_id' IS NOT NULL),
          'missing_invoices',(SELECT count(*) FROM billing_payments p WHERE p.status IN ('CAPTURED','REFUNDED')
            AND NOT EXISTS(SELECT FROM billing_invoices i WHERE i.payment_id=p.id)),
          'review_ids',coalesce(jsonb_agg(id) FILTER (WHERE decision IN ('review','conflict')), '[]'::jsonb))
        FROM billing_import
    """)
    op.execute("""
        CREATE FUNCTION protect_checkout_price() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF (NEW.pricing_snapshot_json::jsonb, NEW.tax_snapshot_json::jsonb, NEW.total_amount_paise,
              NEW.company_id,NEW.plan_id,NEW.employee_count,NEW.currency,NEW.billing_cycle,NEW.gateway_mode)
             IS DISTINCT FROM (OLD.pricing_snapshot_json::jsonb, OLD.tax_snapshot_json::jsonb, OLD.total_amount_paise,
              OLD.company_id,OLD.plan_id,OLD.employee_count,OLD.currency,OLD.billing_cycle,OLD.gateway_mode)
          THEN RAISE EXCEPTION 'Checkout pricing is immutable'; END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""CREATE TRIGGER immutable_checkout BEFORE UPDATE ON billing_checkout_sessions
                  FOR EACH ROW EXECUTE FUNCTION protect_checkout_price()""")


def downgrade():
    # The old release can read its original tables. Retain imported financial history and evidence.
    op.execute("DROP TRIGGER immutable_checkout ON billing_checkout_sessions")
    op.execute("DROP FUNCTION protect_checkout_price()")
    op.drop_index("uq_billing_payment_legacy_once", table_name="billing_payments")
    op.drop_index("uq_billing_payment_order_once", table_name="billing_payments")
