"""Phase-one payroll financial source registry (review draft).

Revision ID: 20261206100000
Revises: 20261205140000
No backfill. This revision does not implement FnF reconciliation.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261206100000"
down_revision = "20261205140000"
branch_labels = None
depends_on = None

DDL = {'payroll_financial_sources': ['CREATE TABLE payroll_financial_sources (\n'
                               '\tid UUID NOT NULL, \n'
                               '\tcompany_id UUID NOT NULL, \n'
                               '\temployee_id UUID NOT NULL, \n'
                               '\tlegal_entity_id UUID, \n'
                               '\tpayroll_period_id UUID NOT NULL, \n'
                               '\tsource_type VARCHAR(32) NOT NULL, \n'
                               '\tsource_id UUID NOT NULL, \n'
                               '\tamount_paise BIGINT NOT NULL, \n'
                               '\tcurrency VARCHAR(3) NOT NULL, \n'
                               '\tsource_version VARCHAR(64) NOT NULL, \n'
                               '\tsource_snapshot JSON NOT NULL, \n'
                               '\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n'
                               '\tCONSTRAINT pk_payroll_financial_sources PRIMARY KEY (id), \n'
                               '\tCONSTRAINT uq_pfs_identity UNIQUE (company_id, source_type, source_id), \n'
                               '\tCONSTRAINT uq_pfs_scope_amount UNIQUE (id, company_id, employee_id, currency, '
                               'amount_paise), \n'
                               '\tCONSTRAINT ck_payroll_financial_sources_pfs_type CHECK (source_type IN '
                               "('ARREAR','VARIABLE_INPUT')), \n"
                               "\tCONSTRAINT ck_payroll_financial_sources_pfs_currency CHECK (currency = 'INR'), \n"
                               '\tCONSTRAINT ck_payroll_financial_sources_pfs_nonzero CHECK (amount_paise <> 0), \n'
                               '\tCONSTRAINT fk_payroll_financial_sources_company_id_companies FOREIGN KEY(company_id) '
                               'REFERENCES companies (id) ON DELETE RESTRICT, \n'
                               '\tCONSTRAINT fk_payroll_financial_sources_employee_id_employees FOREIGN '
                               'KEY(employee_id) REFERENCES employees (id) ON DELETE RESTRICT, \n'
                               '\tCONSTRAINT fk_payroll_financial_sources_legal_entity_id_legal_entities FOREIGN '
                               'KEY(legal_entity_id) REFERENCES legal_entities (id) ON DELETE RESTRICT, \n'
                               '\tCONSTRAINT fk_payroll_financial_sources_payroll_period_id_payroll_periods FOREIGN '
                               'KEY(payroll_period_id) REFERENCES payroll_periods (id) ON DELETE RESTRICT\n'
                               ')',
                               'CREATE INDEX ix_pfs_employee_period ON payroll_financial_sources (company_id, '
                               'employee_id, payroll_period_id)'],
 'payroll_financial_reservations': ['CREATE TABLE payroll_financial_reservations (\n'
                                    '\tid UUID NOT NULL, \n'
                                    '\tfinancial_source_id UUID NOT NULL, \n'
                                    '\tcompany_id UUID NOT NULL, \n'
                                    '\temployee_id UUID NOT NULL, \n'
                                    '\towner_type VARCHAR(24) NOT NULL, \n'
                                    '\tpayroll_run_id UUID, \n'
                                    '\tfnf_settlement_id UUID, \n'
                                    '\treserved_amount_paise BIGINT NOT NULL, \n'
                                    '\tconsumed_amount_paise BIGINT DEFAULT 0 NOT NULL, \n'
                                    '\tcurrency VARCHAR(3) NOT NULL, \n'
                                    '\tstatus VARCHAR(16) NOT NULL, \n'
                                    '\tidempotency_key VARCHAR(64) NOT NULL, \n'
                                    '\treserved_by UUID NOT NULL, \n'
                                    '\treserved_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n'
                                    '\tconsumed_at TIMESTAMP WITH TIME ZONE, \n'
                                    '\treleased_at TIMESTAMP WITH TIME ZONE, \n'
                                    '\trelease_reason TEXT, \n'
                                    '\tCONSTRAINT pk_payroll_financial_reservations PRIMARY KEY (id), \n'
                                    '\tCONSTRAINT fk_pfr_source_scope_amount FOREIGN KEY(financial_source_id, '
                                    'company_id, employee_id, currency, reserved_amount_paise) REFERENCES '
                                    'payroll_financial_sources (id, company_id, employee_id, currency, amount_paise) '
                                    'ON DELETE RESTRICT, \n'
                                    '\tCONSTRAINT ck_payroll_financial_reservations_pfr_owner CHECK ((owner_type = '
                                    "'PAYROLL_RUN' AND payroll_run_id IS NOT NULL AND fnf_settlement_id IS NULL) OR "
                                    "(owner_type = 'FNF_SETTLEMENT' AND payroll_run_id IS NULL AND fnf_settlement_id "
                                    'IS NOT NULL)), \n'
                                    '\tCONSTRAINT ck_payroll_financial_reservations_pfr_state CHECK ((status = '
                                    "'RESERVED' AND consumed_amount_paise = 0 AND consumed_at IS NULL AND released_at "
                                    "IS NULL) OR (status = 'CONSUMED' AND consumed_amount_paise = "
                                    'reserved_amount_paise AND consumed_at IS NOT NULL AND released_at IS NULL) OR '
                                    "(status = 'RELEASED' AND consumed_amount_paise = 0 AND consumed_at IS NULL AND "
                                    'released_at IS NOT NULL AND release_reason IS NOT NULL)), \n'
                                    '\tCONSTRAINT uq_pfr_idempotency UNIQUE (company_id, idempotency_key), \n'
                                    '\tCONSTRAINT fk_payroll_financial_reservations_payroll_run_id_payroll_runs '
                                    'FOREIGN KEY(payroll_run_id) REFERENCES payroll_runs (id) ON DELETE RESTRICT, \n'
                                    '\tCONSTRAINT fk_payroll_financial_reservations_fnf_settlement_id_ful_1ec2 FOREIGN '
                                    'KEY(fnf_settlement_id) REFERENCES full_and_final_settlements (id) ON DELETE '
                                    'RESTRICT, \n'
                                    '\tCONSTRAINT fk_payroll_financial_reservations_reserved_by_users FOREIGN '
                                    'KEY(reserved_by) REFERENCES users (id) ON DELETE RESTRICT\n'
                                    ')',
                                    'CREATE INDEX ix_pfr_fnf ON payroll_financial_reservations (company_id, '
                                    'fnf_settlement_id)',
                                    'CREATE INDEX ix_pfr_run ON payroll_financial_reservations (company_id, '
                                    'payroll_run_id)',
                                    'CREATE UNIQUE INDEX uq_pfr_active_source ON payroll_financial_reservations '
                                    "(financial_source_id) WHERE status IN ('RESERVED','CONSUMED')"],
 'payroll_financial_reversals': ['CREATE TABLE payroll_financial_reversals (\n'
                                 '\tid UUID NOT NULL, \n'
                                 '\tcompany_id UUID NOT NULL, \n'
                                 '\treservation_id UUID NOT NULL, \n'
                                 '\treversal_amount_paise BIGINT NOT NULL, \n'
                                 '\tcurrency VARCHAR(3) NOT NULL, \n'
                                 '\treversal_reason TEXT NOT NULL, \n'
                                 '\tidempotency_key VARCHAR(64) NOT NULL, \n'
                                 '\trequested_by UUID NOT NULL, \n'
                                 '\tapproved_by UUID NOT NULL, \n'
                                 '\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n'
                                 '\tCONSTRAINT pk_payroll_financial_reversals PRIMARY KEY (id), \n'
                                 '\tCONSTRAINT uq_pf_rev_idem UNIQUE (company_id, idempotency_key), \n'
                                 '\tCONSTRAINT ck_payroll_financial_reversals_pf_rev_nonzero CHECK '
                                 '(reversal_amount_paise <> 0), \n'
                                 '\tCONSTRAINT ck_payroll_financial_reversals_pf_rev_dual_actor CHECK (requested_by <> '
                                 'approved_by), \n'
                                 '\tCONSTRAINT ck_payroll_financial_reversals_pf_rev_currency CHECK (currency = '
                                 "'INR'), \n"
                                 '\tCONSTRAINT fk_payroll_financial_reversals_company_id_companies FOREIGN '
                                 'KEY(company_id) REFERENCES companies (id) ON DELETE RESTRICT, \n'
                                 '\tCONSTRAINT fk_payroll_financial_reversals_reservation_id_payroll_f_d1a3 FOREIGN '
                                 'KEY(reservation_id) REFERENCES payroll_financial_reservations (id) ON DELETE '
                                 'RESTRICT, \n'
                                 '\tCONSTRAINT fk_payroll_financial_reversals_requested_by_users FOREIGN '
                                 'KEY(requested_by) REFERENCES users (id) ON DELETE RESTRICT, \n'
                                 '\tCONSTRAINT fk_payroll_financial_reversals_approved_by_users FOREIGN '
                                 'KEY(approved_by) REFERENCES users (id) ON DELETE RESTRICT\n'
                                 ')']}

EXPECTED = {'payroll_financial_sources': {'columns': {'id': ('UUID', False),
                                           'company_id': ('UUID', False),
                                           'employee_id': ('UUID', False),
                                           'legal_entity_id': ('UUID', True),
                                           'payroll_period_id': ('UUID', False),
                                           'source_type': ('VARCHAR(32)', False),
                                           'source_id': ('UUID', False),
                                           'amount_paise': ('BIGINT', False),
                                           'currency': ('VARCHAR(3)', False),
                                           'source_version': ('VARCHAR(64)', False),
                                           'source_snapshot': ('JSON', False),
                                           'created_at': ('TIMESTAMP WITH TIME ZONE', False)},
                               'constraints': ['ck_payroll_financial_sources_pfs_currency',
                                               'ck_payroll_financial_sources_pfs_nonzero',
                                               'ck_payroll_financial_sources_pfs_type',
                                               'fk_payroll_financial_sources_company_id_companies',
                                               'fk_payroll_financial_sources_employee_id_employees',
                                               'fk_payroll_financial_sources_legal_entity_id_legal_entities',
                                               'fk_payroll_financial_sources_payroll_period_id_payroll_periods',
                                               'pk_payroll_financial_sources',
                                               'uq_pfs_identity',
                                               'uq_pfs_scope_amount'],
                               'indexes': ['ix_pfs_employee_period']},
 'payroll_financial_reservations': {'columns': {'id': ('UUID', False),
                                                'financial_source_id': ('UUID', False),
                                                'company_id': ('UUID', False),
                                                'employee_id': ('UUID', False),
                                                'owner_type': ('VARCHAR(24)', False),
                                                'payroll_run_id': ('UUID', True),
                                                'fnf_settlement_id': ('UUID', True),
                                                'reserved_amount_paise': ('BIGINT', False),
                                                'consumed_amount_paise': ('BIGINT', False),
                                                'currency': ('VARCHAR(3)', False),
                                                'status': ('VARCHAR(16)', False),
                                                'idempotency_key': ('VARCHAR(64)', False),
                                                'reserved_by': ('UUID', False),
                                                'reserved_at': ('TIMESTAMP WITH TIME ZONE', False),
                                                'consumed_at': ('TIMESTAMP WITH TIME ZONE', True),
                                                'released_at': ('TIMESTAMP WITH TIME ZONE', True),
                                                'release_reason': ('TEXT', True)},
                                    'constraints': ['ck_payroll_financial_reservations_pfr_owner',
                                                    'ck_payroll_financial_reservations_pfr_state',
                                                    'fk_payroll_financial_reservations_fnf_settlement_id_full_and_final_settlements',
                                                    'fk_payroll_financial_reservations_payroll_run_id_payroll_runs',
                                                    'fk_payroll_financial_reservations_reserved_by_users',
                                                    'fk_pfr_source_scope_amount',
                                                    'pk_payroll_financial_reservations',
                                                    'uq_pfr_idempotency'],
                                    'indexes': ['ix_pfr_fnf', 'ix_pfr_run', 'uq_pfr_active_source']},
 'payroll_financial_reversals': {'columns': {'id': ('UUID', False),
                                             'company_id': ('UUID', False),
                                             'reservation_id': ('UUID', False),
                                             'reversal_amount_paise': ('BIGINT', False),
                                             'currency': ('VARCHAR(3)', False),
                                             'reversal_reason': ('TEXT', False),
                                             'idempotency_key': ('VARCHAR(64)', False),
                                             'requested_by': ('UUID', False),
                                             'approved_by': ('UUID', False),
                                             'created_at': ('TIMESTAMP WITH TIME ZONE', False)},
                                 'constraints': ['ck_payroll_financial_reversals_pf_rev_currency',
                                                 'ck_payroll_financial_reversals_pf_rev_dual_actor',
                                                 'ck_payroll_financial_reversals_pf_rev_nonzero',
                                                 'fk_payroll_financial_reversals_approved_by_users',
                                                 'fk_payroll_financial_reversals_company_id_companies',
                                                 'fk_payroll_financial_reversals_requested_by_users',
                                                 'fk_payroll_financial_reversals_reservation_id_payroll_financial_reservations',
                                                 'pk_payroll_financial_reversals',
                                                 'uq_pf_rev_idem'],
                                 'indexes': []}}

def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Financial ownership migration requires PostgreSQL.")
    for name, statements in DDL.items():
        inspector = sa.inspect(bind)
        if not inspector.has_table(name):
            for sql in statements:
                op.execute(sa.text(sql))
            continue
        # Earlier registry migrations may have created new ORM tables on a
        # fresh database. Never silently accept a different model design.
        expected = EXPECTED[name]
        actual = {c["name"]: (str(c["type"].compile(dialect=bind.dialect)), c["nullable"]) for c in inspector.get_columns(name)}
        constraints = {inspector.get_pk_constraint(name).get("name")}
        for getter in (inspector.get_foreign_keys, inspector.get_unique_constraints, inspector.get_check_constraints):
            constraints.update(c["name"] for c in getter(name))
        indexes = {i["name"] for i in inspector.get_indexes(name)}
        if actual != expected["columns"] or not set(expected["constraints"]).issubset(constraints) or not set(expected["indexes"]).issubset(indexes):
            raise RuntimeError(f"Existing {name} differs from the reviewed registry. Reconcile manually.")
        if name == "payroll_financial_reservations":
            active = next(i for i in inspector.get_indexes(name) if i["name"] == "uq_pfr_active_source")
            if not active.get("unique") or active.get("column_names") != ["financial_source_id"] or not active.get("dialect_options", {}).get("postgresql_where"):
                raise RuntimeError("Existing active reservation index is incompatible.")
        # This initial migration must not adopt pre-existing financial data.
        count = bind.execute(sa.text(f'SELECT count(*) FROM "{name}"')).scalar_one()
        if count:
            raise RuntimeError(f"Existing {name} contains records; audited adoption is required.")


def downgrade():
    raise RuntimeError("Financial audit history cannot be automatically dropped. Use an approved reconciliation migration.")
