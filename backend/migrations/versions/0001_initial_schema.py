"""Initial schema: the whole logical model of blueprint section 3.

Creates the private/market/research/ops schemas, every table with PK/FK/UQ/CHECK constraints
and indexes, seeds the currency reference (USD, CRC), and installs the PL/pgSQL ledger
invariants (deferred balance check, posted-entry immutability, coordinated purge bypass).
This revision is self-contained: it must not import application code.

Revision ID: 0001
Revises:
Create Date: 2026-12-25 17:02:02.781804
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0001'
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMAS = ("private", "market", "research", "ops")

# Currency reference seed (ISO 4217). Further currencies are added by later migrations.
CURRENCY_SEED = """
INSERT INTO market.currency (code, name, minor_units) VALUES
    ('USD', 'US Dollar', 2),
    ('CRC', 'Costa Rican Colon', 2)
"""

# ---------------------------------------------------------------------------------------------
# PL/pgSQL invariants. SQLSTATE class 23 (integrity) so drivers raise IntegrityError; each
# RAISE names a pseudo-constraint so callers can map errors without parsing messages.
# The only bypass is a transaction-local `SET LOCAL app.allow_purge = 'on'` (coordinated purge).
# ---------------------------------------------------------------------------------------------
FUNCTIONS = [
    """
CREATE FUNCTION private.purge_enabled() RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT coalesce(current_setting('app.allow_purge', true), '') = 'on'
$$
""",
    # Deferred balance check: posted/reversed entries need >= 2 postings, every posting in the
    # workspace book currency, and sum(signed_amount_book) = 0 exactly.
    """
CREATE FUNCTION private.assert_entry_balanced(p_entry_id uuid) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    v_status text;
    v_book text;
    v_count integer;
    v_sum numeric;
    v_wrong_book integer;
BEGIN
    SELECT e.status, w.book_currency INTO v_status, v_book
    FROM private.journal_entry e JOIN private.workspace w ON w.id = e.workspace_id
    WHERE e.id = p_entry_id;
    IF NOT FOUND OR v_status = 'draft' THEN
        RETURN;
    END IF;
    SELECT count(*), coalesce(sum(p.signed_amount_book), 0),
           count(*) FILTER (WHERE p.book_currency <> v_book)
    INTO v_count, v_sum, v_wrong_book
    FROM private.posting p WHERE p.entry_id = p_entry_id;
    IF v_count < 2 THEN
        RAISE EXCEPTION 'journal entry % has % posting(s); at least 2 required', p_entry_id, v_count
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_entry_min_postings';
    END IF;
    IF v_wrong_book > 0 THEN
        RAISE EXCEPTION 'journal entry % has postings outside the workspace book currency', p_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_entry_book_currency';
    END IF;
    IF v_sum <> 0 THEN
        RAISE EXCEPTION 'journal entry % is unbalanced in book currency', p_entry_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_entry_balanced';
    END IF;
END
$$
""",
    """
CREATE FUNCTION private.trg_posting_balance() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        PERFORM private.assert_entry_balanced(OLD.entry_id);
    END IF;
    IF TG_OP = 'INSERT' OR (TG_OP = 'UPDATE' AND NEW.entry_id IS DISTINCT FROM OLD.entry_id) THEN
        PERFORM private.assert_entry_balanced(NEW.entry_id);
    END IF;
    RETURN NULL;
END
$$
""",
    """
CREATE FUNCTION private.trg_journal_entry_balance() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM private.assert_entry_balanced(NEW.id);
    RETURN NULL;
END
$$
""",
    # Postings may only change while their entry is a draft; also checks account denomination
    # and the workspace book currency at write time.
    """
CREATE FUNCTION private.trg_posting_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_status text;
    v_account_currency text;
    v_book text;
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT status INTO v_status FROM private.journal_entry WHERE id = OLD.entry_id;
        IF FOUND AND v_status <> 'draft' AND NOT private.purge_enabled() THEN
            RAISE EXCEPTION 'postings of a % journal entry are immutable', v_status
                USING ERRCODE = 'restrict_violation', CONSTRAINT = 'ledger_posted_immutable';
        END IF;
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        IF private.purge_enabled() THEN
            RETURN NEW;
        END IF;
    END IF;

    -- INSERT or UPDATE: the (new) entry must be a draft; lock it against concurrent posting.
    SELECT status INTO v_status FROM private.journal_entry
    WHERE id = NEW.entry_id AND workspace_id = NEW.workspace_id FOR SHARE;
    IF FOUND AND v_status <> 'draft' THEN
        RAISE EXCEPTION 'cannot add or move postings into a % journal entry', v_status
            USING ERRCODE = 'restrict_violation', CONSTRAINT = 'ledger_posted_immutable';
    END IF;

    SELECT currency INTO v_account_currency FROM private.account
    WHERE id = NEW.account_id AND workspace_id = NEW.workspace_id;
    IF v_account_currency IS NOT NULL AND v_account_currency <> NEW.currency THEN
        RAISE EXCEPTION 'posting currency % does not match account denomination %',
                NEW.currency, v_account_currency
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_posting_account_currency';
    END IF;

    SELECT book_currency INTO v_book FROM private.workspace WHERE id = NEW.workspace_id;
    IF v_book IS NOT NULL AND v_book <> NEW.book_currency THEN
        RAISE EXCEPTION 'posting book currency % differs from workspace book currency %',
                NEW.book_currency, v_book
            USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_entry_book_currency';
    END IF;
    RETURN NEW;
END
$$
""",
    # Posted entries are immutable; the only allowed change is the status-only transition
    # posted -> reversed (the reversal entry itself carries reversal_of).
    """
CREATE FUNCTION private.trg_journal_entry_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_cmp private.journal_entry;
BEGIN
    IF OLD.status = 'draft' THEN
        IF TG_OP = 'UPDATE' AND NEW.status = 'reversed' THEN
            RAISE EXCEPTION 'a draft journal entry cannot be reversed'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'ledger_entry_status_transition';
        END IF;
        RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    IF private.purge_enabled() THEN
        RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.status = 'posted' AND NEW.status = 'reversed' THEN
        v_cmp := NEW;
        v_cmp.status := OLD.status;
        IF v_cmp IS NOT DISTINCT FROM OLD THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'a % journal entry is immutable; correct it with a reversal', OLD.status
        USING ERRCODE = 'restrict_violation', CONSTRAINT = 'ledger_posted_immutable';
END
$$
""",
    """
CREATE FUNCTION private.trg_workspace_book_currency_fixed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.book_currency IS DISTINCT FROM OLD.book_currency THEN
        RAISE EXCEPTION 'workspace book currency is immutable'
            USING ERRCODE = 'restrict_violation', CONSTRAINT = 'workspace_book_currency_fixed';
    END IF;
    RETURN NEW;
END
$$
""",
    """
CREATE FUNCTION private.trg_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF private.purge_enabled() THEN
        RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    RAISE EXCEPTION '%.% is append-only', TG_TABLE_SCHEMA, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation', CONSTRAINT = 'append_only';
END
$$
""",
    """
CREATE FUNCTION private.trg_import_profile_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.workspace_id, NEW.name, NEW.version, NEW.format, NEW.configuration)
       IS DISTINCT FROM (OLD.workspace_id, OLD.name, OLD.version, OLD.format, OLD.configuration)
       AND NOT private.purge_enabled() THEN
        RAISE EXCEPTION 'import profile versions are immutable; create a new version'
            USING ERRCODE = 'restrict_violation', CONSTRAINT = 'import_profile_immutable';
    END IF;
    RETURN NEW;
END
$$
""",
    # An event may belong to at most one confirmed transfer match, on either side.
    """
CREATE FUNCTION private.trg_transfer_match_exclusive() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status <> 'confirmed' THEN
        RETURN NEW;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('transfer_match:' || NEW.workspace_id::text, 0));
    IF EXISTS (
        SELECT 1 FROM private.transfer_match m
        WHERE m.status = 'confirmed' AND m.id <> NEW.id
          AND (m.event_a IN (NEW.event_a, NEW.event_b) OR m.event_b IN (NEW.event_a, NEW.event_b))
    ) THEN
        RAISE EXCEPTION 'source event already belongs to a confirmed transfer match'
            USING ERRCODE = 'unique_violation', CONSTRAINT = 'transfer_match_event_exclusive';
    END IF;
    RETURN NEW;
END
$$
""",
]

TRIGGERS = [
    """
CREATE CONSTRAINT TRIGGER posting_balance_check
    AFTER INSERT OR UPDATE OR DELETE ON private.posting
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION private.trg_posting_balance()
""",
    """
CREATE CONSTRAINT TRIGGER journal_entry_balance_check
    AFTER INSERT OR UPDATE ON private.journal_entry
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION private.trg_journal_entry_balance()
""",
    """
CREATE TRIGGER posting_guard
    BEFORE INSERT OR UPDATE OR DELETE ON private.posting
    FOR EACH ROW EXECUTE FUNCTION private.trg_posting_guard()
""",
    """
CREATE TRIGGER journal_entry_guard
    BEFORE UPDATE OR DELETE ON private.journal_entry
    FOR EACH ROW EXECUTE FUNCTION private.trg_journal_entry_guard()
""",
    """
CREATE TRIGGER workspace_book_currency_fixed
    BEFORE UPDATE OF book_currency ON private.workspace
    FOR EACH ROW EXECUTE FUNCTION private.trg_workspace_book_currency_fixed()
""",
    """
CREATE TRIGGER audit_event_append_only
    BEFORE UPDATE OR DELETE ON private.audit_event
    FOR EACH ROW EXECUTE FUNCTION private.trg_append_only()
""",
    """
CREATE TRIGGER import_profile_immutable
    BEFORE UPDATE ON private.import_profile
    FOR EACH ROW EXECUTE FUNCTION private.trg_import_profile_immutable()
""",
    """
CREATE TRIGGER transfer_match_exclusive
    BEFORE INSERT OR UPDATE ON private.transfer_match
    FOR EACH ROW EXECUTE FUNCTION private.trg_transfer_match_exclusive()
""",
]

FUNCTION_SIGNATURES = [
    "private.trg_transfer_match_exclusive()",
    "private.trg_import_profile_immutable()",
    "private.trg_append_only()",
    "private.trg_workspace_book_currency_fixed()",
    "private.trg_journal_entry_guard()",
    "private.trg_posting_guard()",
    "private.trg_journal_entry_balance()",
    "private.trg_posting_balance()",
    "private.assert_entry_balanced(uuid)",
    "private.purge_enabled()",
]



def upgrade() -> None:
    for schema in SCHEMAS:
        op.execute(f'CREATE SCHEMA IF NOT EXISTS {schema}')
    # ### commands auto generated by Alembic - please adjust! ###
    op.create_table('currency',
    sa.Column('code', sa.String(length=3), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('minor_units', sa.SmallInteger(), nullable=False),
    sa.CheckConstraint("code ~ '^[A-Z]{3}$'", name=op.f('ck_currency_code_iso')),
    sa.CheckConstraint('minor_units BETWEEN 0 AND 4', name=op.f('ck_currency_minor_units_range')),
    sa.PrimaryKeyConstraint('code', name=op.f('pk_currency')),
    schema='market'
    )
    op.create_table('issuer',
    sa.Column('cik', sa.CHAR(length=10), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('metadata', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('fetched_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("cik ~ '^[0-9]{10}$'", name=op.f('ck_issuer_cik_format')),
    sa.PrimaryKeyConstraint('cik', name=op.f('pk_issuer')),
    schema='research'
    )
    op.create_table('macro_series',
    sa.Column('series_id', sa.String(length=64), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('units', sa.Text(), nullable=True),
    sa.Column('frequency', sa.String(length=32), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('source_uri', sa.Text(), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
    sa.PrimaryKeyConstraint('series_id', name=op.f('pk_macro_series')),
    schema='research'
    )
    op.create_table('research_run',
    sa.Column('question_redacted', sa.Text(), nullable=False),
    sa.Column('model_id', sa.String(length=128), nullable=True),
    sa.Column('retrieval_version', sa.String(length=32), nullable=False),
    sa.Column('prompt_version', sa.String(length=32), nullable=True),
    sa.Column('as_of_date', sa.Date(), nullable=True),
    sa.Column('status', sa.String(length=32), nullable=False),
    sa.Column('output', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('latency_ms', sa.Integer(), nullable=True),
    sa.Column('token_counts', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('latency_ms IS NULL OR latency_ms >= 0', name=op.f('ck_research_run_latency_nonnegative')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_research_run')),
    schema='research'
    )
    op.create_table('fx_rate',
    sa.Column('base_currency', sa.String(length=3), nullable=False),
    sa.Column('quote_currency', sa.String(length=3), nullable=False),
    sa.Column('rate_date', sa.Date(), nullable=False),
    sa.Column('price_kind', sa.Enum('buy', 'sell', 'mid', 'actual', 'reference', name='price_kind', native_enum=False, create_constraint=True, length=32), nullable=False),
    sa.Column('rate', sa.Numeric(precision=28, scale=12), nullable=False),
    sa.Column('source', sa.String(length=64), nullable=False),
    sa.Column('retrieved_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('revision', sa.Integer(), server_default='1', nullable=False),
    sa.Column('source_uri', sa.Text(), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.CheckConstraint('base_currency <> quote_currency', name=op.f('ck_fx_rate_distinct_pair')),
    sa.CheckConstraint('rate > 0', name=op.f('ck_fx_rate_rate_positive')),
    sa.CheckConstraint('revision >= 1', name=op.f('ck_fx_rate_revision_positive')),
    sa.ForeignKeyConstraint(['base_currency'], ['market.currency.code'], name=op.f('fk_fx_rate_base_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['quote_currency'], ['market.currency.code'], name=op.f('fk_fx_rate_quote_currency_currency'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_fx_rate')),
    sa.UniqueConstraint('base_currency', 'quote_currency', 'rate_date', 'price_kind', 'source', 'revision', name='uq_fx_rate_pair_date_kind_source_revision'),
    schema='market'
    )
    op.create_index('ix_fx_rate_pair_date_desc', 'fx_rate', ['base_currency', 'quote_currency', sa.literal_column('rate_date DESC')], unique=False, schema='market')
    op.create_table('instrument',
    sa.Column('symbol', sa.String(length=32), nullable=False),
    sa.Column('exchange', sa.String(length=32), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('type', sa.String(length=16), nullable=False),
    sa.Column('quote_currency', sa.String(length=3), nullable=False),
    sa.Column('isin', sa.String(length=12), nullable=True),
    sa.Column('active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.CheckConstraint("isin IS NULL OR isin ~ '^[A-Z]{2}[A-Z0-9]{9}[0-9]$'", name=op.f('ck_instrument_isin_format')),
    sa.ForeignKeyConstraint(['quote_currency'], ['market.currency.code'], name=op.f('fk_instrument_quote_currency_currency'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_instrument')),
    sa.UniqueConstraint('symbol', 'exchange', name=op.f('uq_instrument_symbol_exchange')),
    schema='private'
    )
    op.create_table('workspace',
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('home_currency', sa.String(length=3), nullable=False),
    sa.Column('book_currency', sa.String(length=3), server_default='USD', nullable=False),
    sa.Column('timezone', sa.String(length=64), server_default='UTC', nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("home_currency IN ('USD', 'CRC')", name=op.f('ck_workspace_home_currency_supported')),
    sa.CheckConstraint('length(btrim(name)) > 0', name=op.f('ck_workspace_name_not_blank')),
    sa.ForeignKeyConstraint(['book_currency'], ['market.currency.code'], name=op.f('fk_workspace_book_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['home_currency'], ['market.currency.code'], name=op.f('fk_workspace_home_currency_currency'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_workspace')),
    schema='private'
    )
    op.create_table('filing',
    sa.Column('accession', sa.String(length=20), nullable=False),
    sa.Column('cik', sa.CHAR(length=10), nullable=False),
    sa.Column('form', sa.String(length=32), nullable=False),
    sa.Column('report_period_end', sa.Date(), nullable=True),
    sa.Column('filed_date', sa.Date(), nullable=False),
    sa.Column('accepted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('primary_document', sa.Text(), nullable=True),
    sa.Column('source_url', sa.Text(), nullable=False),
    sa.Column('fetched_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('content_hash', sa.String(length=64), nullable=True),
    sa.CheckConstraint("accession ~ '^[0-9]{10}-[0-9]{2}-[0-9]{6}$'", name=op.f('ck_filing_accession_format')),
    sa.ForeignKeyConstraint(['cik'], ['research.issuer.cik'], name=op.f('fk_filing_cik_issuer'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('accession', name=op.f('pk_filing')),
    schema='research'
    )
    op.create_index('ix_filing_cik_filed_date', 'filing', ['cik', 'filed_date'], unique=False, schema='research')
    op.create_table('macro_observation',
    sa.Column('series_id', sa.String(length=64), nullable=False),
    sa.Column('observation_date', sa.Date(), nullable=False),
    sa.Column('realtime_start', sa.Date(), nullable=False),
    sa.Column('realtime_end', sa.Date(), nullable=False),
    sa.Column('value', sa.Numeric(), nullable=True),
    sa.Column('retrieved_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('revision', sa.Integer(), server_default='1', nullable=False),
    sa.CheckConstraint('realtime_end >= realtime_start', name=op.f('ck_macro_observation_realtime_order')),
    sa.CheckConstraint('revision >= 1', name=op.f('ck_macro_observation_revision_positive')),
    sa.ForeignKeyConstraint(['series_id'], ['research.macro_series.series_id'], name=op.f('fk_macro_observation_series_id_macro_series'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('series_id', 'observation_date', 'realtime_start', 'realtime_end', 'revision', name=op.f('pk_macro_observation')),
    schema='research'
    )
    op.create_table('security_price',
    sa.Column('instrument_id', sa.Uuid(), nullable=False),
    sa.Column('price_date', sa.Date(), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('close', sa.Numeric(precision=28, scale=12), nullable=False),
    sa.Column('adjusted_close', sa.Numeric(precision=28, scale=12), nullable=True),
    sa.Column('source', sa.String(length=64), nullable=False),
    sa.Column('retrieved_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('revision', sa.Integer(), server_default='1', nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.CheckConstraint('adjusted_close IS NULL OR adjusted_close > 0', name=op.f('ck_security_price_adjusted_close_positive')),
    sa.CheckConstraint('close > 0', name=op.f('ck_security_price_close_positive')),
    sa.CheckConstraint('revision >= 1', name=op.f('ck_security_price_revision_positive')),
    sa.ForeignKeyConstraint(['currency'], ['market.currency.code'], name=op.f('fk_security_price_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['instrument_id'], ['private.instrument.id'], name=op.f('fk_security_price_instrument_id_instrument'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_security_price')),
    sa.UniqueConstraint('instrument_id', 'price_date', 'source', 'revision', name=op.f('uq_security_price_instrument_id_price_date_source_revision')),
    schema='market'
    )
    op.create_index('ix_security_price_instrument_date_desc', 'security_price', ['instrument_id', sa.literal_column('price_date DESC')], unique=False, schema='market')
    op.create_table('job',
    sa.Column('workspace_id', sa.Uuid(), nullable=True),
    sa.Column('job_type', sa.String(length=64), nullable=False),
    sa.Column('resource_id', sa.Text(), nullable=True),
    sa.Column('idempotency_key', sa.String(length=200), nullable=False),
    sa.Column('state', sa.Enum('queued', 'running', 'succeeded', 'failed', 'cancelled', name='state', native_enum=False, create_constraint=True, length=32), server_default='queued', nullable=False),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('max_attempts', sa.Integer(), server_default='5', nullable=False),
    sa.Column('next_run_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('heartbeat_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('error_code', sa.String(length=64), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('attempts >= 0', name=op.f('ck_job_attempts_nonnegative')),
    sa.CheckConstraint('max_attempts >= 1', name=op.f('ck_job_max_attempts_positive')),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_job_workspace_id_workspace'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_job')),
    sa.UniqueConstraint('idempotency_key', name=op.f('uq_job_idempotency_key')),
    schema='ops'
    )
    op.create_index('ix_job_state_next_run_at', 'job', ['state', 'next_run_at'], unique=False, schema='ops')
    op.create_table('account',
    sa.Column('label', sa.Text(), nullable=False),
    sa.Column('institution_alias', sa.Text(), nullable=True),
    sa.Column('type', sa.Enum('asset', 'liability', 'income', 'expense', 'equity', name='type', native_enum=False, create_constraint=True, length=32), nullable=False),
    sa.Column('subtype', sa.String(length=32), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=True),
    sa.Column('status', sa.Enum('active', 'closed', name='status', native_enum=False, create_constraint=True, length=32), server_default='active', nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("subtype NOT IN ('checking', 'savings', 'cash', 'credit_card', 'broker_cash') OR currency IS NOT NULL", name=op.f('ck_account_cash_account_has_currency')),
    sa.CheckConstraint('length(btrim(label)) > 0', name=op.f('ck_account_label_not_blank')),
    sa.ForeignKeyConstraint(['currency'], ['market.currency.code'], name=op.f('fk_account_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_account_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_account')),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_account_workspace_id_id')),
    sa.UniqueConstraint('workspace_id', 'label', name=op.f('uq_account_workspace_id_label')),
    schema='private'
    )
    op.create_table('audit_event',
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.Column('action', sa.String(length=64), nullable=False),
    sa.Column('entity_type', sa.String(length=64), nullable=False),
    sa.Column('entity_id', sa.Uuid(), nullable=True),
    sa.Column('actor', sa.String(length=64), nullable=False),
    sa.Column('occurred_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('reason_code', sa.String(length=64), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_audit_event_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_audit_event')),
    schema='private'
    )
    op.create_table('category',
    sa.Column('parent_id', sa.Uuid(), nullable=True),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('flow_group', sa.String(length=32), nullable=False),
    sa.Column('active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint('length(btrim(name)) > 0', name=op.f('ck_category_name_not_blank')),
    sa.CheckConstraint('parent_id IS NULL OR parent_id <> id', name=op.f('ck_category_not_own_parent')),
    sa.ForeignKeyConstraint(['workspace_id', 'parent_id'], ['private.category.workspace_id', 'private.category.id'], name=op.f('fk_category_workspace_id_parent_id_category'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_category_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_category')),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_category_workspace_id_id')),
    sa.UniqueConstraint('workspace_id', 'parent_id', 'name', name=op.f('uq_category_workspace_id_parent_id_name'), postgresql_nulls_not_distinct=True),
    schema='private'
    )
    op.create_table('import_profile',
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('format', sa.String(length=32), nullable=False),
    sa.Column('configuration', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('version >= 1', name=op.f('ck_import_profile_version_positive')),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_import_profile_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_import_profile')),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_import_profile_workspace_id_id')),
    sa.UniqueConstraint('workspace_id', 'name', 'version', name=op.f('uq_import_profile_workspace_id_name_version')),
    schema='private'
    )
    op.create_table('instrument_identifier',
    sa.Column('instrument_id', sa.Uuid(), nullable=False),
    sa.Column('namespace', sa.String(length=32), nullable=False),
    sa.Column('identifier', sa.String(length=64), nullable=False),
    sa.Column('valid_from', sa.Date(), server_default=sa.text("'1900-01-01'::date"), nullable=False),
    sa.Column('valid_to', sa.Date(), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.CheckConstraint('valid_to IS NULL OR valid_to >= valid_from', name=op.f('ck_instrument_identifier_validity_order')),
    sa.ForeignKeyConstraint(['instrument_id'], ['private.instrument.id'], name=op.f('fk_instrument_identifier_instrument_id_instrument'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_instrument_identifier')),
    schema='private'
    )
    op.create_index(op.f('ix_instrument_identifier_instrument_id'), 'instrument_identifier', ['instrument_id'], unique=False, schema='private')
    op.create_index('uq_instrument_identifier_current', 'instrument_identifier', ['namespace', 'identifier'], unique=True, schema='private', postgresql_where=sa.text('valid_to IS NULL'))
    op.create_table('source_file',
    sa.Column('source_type', sa.String(length=32), nullable=False),
    sa.Column('content_sha256', sa.String(length=64), nullable=False),
    sa.Column('encrypted_blob_ref', sa.Text(), nullable=False),
    sa.Column('byte_size', sa.BigInteger(), nullable=False),
    sa.Column('parser_version', sa.String(length=32), nullable=True),
    sa.Column('imported_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('retention_until', sa.Date(), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name=op.f('ck_source_file_sha256_hex')),
    sa.CheckConstraint('byte_size > 0', name=op.f('ck_source_file_byte_size_positive')),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_source_file_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_source_file')),
    sa.UniqueConstraint('workspace_id', 'content_sha256', name=op.f('uq_source_file_workspace_id_content_sha256')),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_source_file_workspace_id_id')),
    schema='private'
    )
    op.create_table('valuation_run',
    sa.Column('as_of_date', sa.Date(), nullable=False),
    sa.Column('reporting_currency', sa.String(length=3), nullable=False),
    sa.Column('policy_version', sa.String(length=32), nullable=False),
    sa.Column('input_manifest_hash', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(length=32), nullable=False),
    sa.Column('computed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('coverage', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['reporting_currency'], ['market.currency.code'], name=op.f('fk_valuation_run_reporting_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_valuation_run_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_valuation_run')),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_valuation_run_workspace_id_id')),
    schema='private'
    )
    op.create_index('ix_valuation_run_ws_as_of', 'valuation_run', ['workspace_id', 'as_of_date'], unique=False, schema='private')
    op.create_table('filing_revision',
    sa.Column('accession', sa.String(length=20), nullable=False),
    sa.Column('content_hash', sa.String(length=64), nullable=False),
    sa.Column('fetched_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('public_blob_ref', sa.Text(), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.ForeignKeyConstraint(['accession'], ['research.filing.accession'], name=op.f('fk_filing_revision_accession_filing'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_filing_revision')),
    sa.UniqueConstraint('accession', 'content_hash', name=op.f('uq_filing_revision_accession_content_hash')),
    schema='research'
    )
    op.create_table('import_batch',
    sa.Column('file_id', sa.Uuid(), nullable=False),
    sa.Column('account_id', sa.Uuid(), nullable=True),
    sa.Column('profile_id', sa.Uuid(), nullable=True),
    sa.Column('parser_version', sa.String(length=32), nullable=False),
    sa.Column('status', sa.Enum('uploaded', 'validated', 'review_required', 'approved', 'posted', 'reconciled', 'discrepancy', 'failed', name='status', native_enum=False, create_constraint=True, length=32), server_default='uploaded', nullable=False),
    sa.Column('counters', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('reconciliation_status', sa.Enum('pending', 'unverified', 'reconciled', 'discrepancy', name='reconciliation_status', native_enum=False, create_constraint=True, length=32), server_default='pending', nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['workspace_id', 'account_id'], ['private.account.workspace_id', 'private.account.id'], name=op.f('fk_import_batch_workspace_id_account_id_account'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'file_id'], ['private.source_file.workspace_id', 'private.source_file.id'], name=op.f('fk_import_batch_workspace_id_file_id_source_file'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'profile_id'], ['private.import_profile.workspace_id', 'private.import_profile.id'], name=op.f('fk_import_batch_workspace_id_profile_id_import_profile'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_import_batch_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_import_batch')),
    sa.UniqueConstraint('workspace_id', 'file_id', 'profile_id', 'parser_version', name=op.f('uq_import_batch_workspace_id_file_id_profile_id_parser_version'), postgresql_nulls_not_distinct=True),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_import_batch_workspace_id_id')),
    schema='private'
    )
    op.create_table('position_snapshot',
    sa.Column('account_id', sa.Uuid(), nullable=False),
    sa.Column('instrument_id', sa.Uuid(), nullable=False),
    sa.Column('as_of_date', sa.Date(), nullable=False),
    sa.Column('quantity', sa.Numeric(precision=28, scale=12), nullable=False),
    sa.Column('reported_price', sa.Numeric(precision=28, scale=12), nullable=True),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('reported_market_value', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('source_file_id', sa.Uuid(), nullable=False),
    sa.Column('quality', sa.String(length=32), server_default='reported', nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint('reported_price IS NULL OR reported_price > 0', name=op.f('ck_position_snapshot_price_positive')),
    sa.ForeignKeyConstraint(['currency'], ['market.currency.code'], name=op.f('fk_position_snapshot_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['instrument_id'], ['private.instrument.id'], name=op.f('fk_position_snapshot_instrument_id_instrument'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'account_id'], ['private.account.workspace_id', 'private.account.id'], name=op.f('fk_position_snapshot_workspace_id_account_id_account'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'source_file_id'], ['private.source_file.workspace_id', 'private.source_file.id'], name=op.f('fk_position_snapshot_workspace_id_source_file_id_source_file'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_position_snapshot_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_position_snapshot')),
    sa.UniqueConstraint('account_id', 'instrument_id', 'as_of_date', 'source_file_id', name='uq_position_snapshot_account_instrument_date_file'),
    schema='private'
    )
    op.create_table('valuation_item',
    sa.Column('run_id', sa.Uuid(), nullable=False),
    sa.Column('account_id', sa.Uuid(), nullable=False),
    sa.Column('instrument_id', sa.Uuid(), nullable=True),
    sa.Column('native_value', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('native_currency', sa.String(length=3), nullable=False),
    sa.Column('rate_id', sa.Uuid(), nullable=True),
    sa.Column('price_id', sa.Uuid(), nullable=True),
    sa.Column('reporting_value', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('quality_reason', sa.String(length=64), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint('reporting_value IS NOT NULL OR quality_reason IS NOT NULL', name=op.f('ck_valuation_item_missing_value_has_reason')),
    sa.ForeignKeyConstraint(['instrument_id'], ['private.instrument.id'], name=op.f('fk_valuation_item_instrument_id_instrument'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['native_currency'], ['market.currency.code'], name=op.f('fk_valuation_item_native_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['price_id'], ['market.security_price.id'], name=op.f('fk_valuation_item_price_id_security_price'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['rate_id'], ['market.fx_rate.id'], name=op.f('fk_valuation_item_rate_id_fx_rate'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'account_id'], ['private.account.workspace_id', 'private.account.id'], name=op.f('fk_valuation_item_workspace_id_account_id_account'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'run_id'], ['private.valuation_run.workspace_id', 'private.valuation_run.id'], name=op.f('fk_valuation_item_workspace_id_run_id_valuation_run'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_valuation_item_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_valuation_item')),
    schema='private'
    )
    op.create_index('ix_valuation_item_run_id', 'valuation_item', ['run_id'], unique=False, schema='private')
    op.create_table('chunk',
    sa.Column('filing_revision_id', sa.Uuid(), nullable=False),
    sa.Column('section', sa.Text(), nullable=True),
    sa.Column('ordinal', sa.Integer(), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('text_hash', sa.String(length=64), nullable=False),
    sa.Column('start_offset', sa.Integer(), nullable=False),
    sa.Column('end_offset', sa.Integer(), nullable=False),
    sa.Column('search_vector', postgresql.TSVECTOR(), sa.Computed("to_tsvector('english'::regconfig, text)", persisted=True), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.CheckConstraint('ordinal >= 0', name=op.f('ck_chunk_ordinal_nonnegative')),
    sa.CheckConstraint('start_offset >= 0 AND end_offset >= start_offset', name=op.f('ck_chunk_offsets_order')),
    sa.ForeignKeyConstraint(['filing_revision_id'], ['research.filing_revision.id'], name=op.f('fk_chunk_filing_revision_id_filing_revision'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_chunk')),
    sa.UniqueConstraint('filing_revision_id', 'ordinal', name=op.f('uq_chunk_filing_revision_id_ordinal')),
    schema='research'
    )
    op.create_index('ix_chunk_search_vector', 'chunk', ['search_vector'], unique=False, schema='research', postgresql_using='gin')
    op.create_table('fact',
    sa.Column('accession', sa.String(length=20), nullable=False),
    sa.Column('cik', sa.CHAR(length=10), nullable=False),
    sa.Column('taxonomy', sa.String(length=32), nullable=False),
    sa.Column('tag', sa.String(length=255), nullable=False),
    sa.Column('unit', sa.String(length=64), nullable=False),
    sa.Column('start_date', sa.Date(), nullable=True),
    sa.Column('end_date', sa.Date(), nullable=False),
    sa.Column('fiscal_year', sa.SmallInteger(), nullable=True),
    sa.Column('fiscal_period', sa.String(length=8), nullable=True),
    sa.Column('value', sa.Numeric(), nullable=False),
    sa.Column('filed_date', sa.Date(), nullable=False),
    sa.Column('frame', sa.String(length=32), nullable=True),
    sa.Column('source_revision_id', sa.Uuid(), nullable=True),
    sa.Column('fact_hash', sa.String(length=64), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.CheckConstraint('start_date IS NULL OR start_date <= end_date', name=op.f('ck_fact_period_order')),
    sa.ForeignKeyConstraint(['accession'], ['research.filing.accession'], name=op.f('fk_fact_accession_filing'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['cik'], ['research.issuer.cik'], name=op.f('fk_fact_cik_issuer'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['source_revision_id'], ['research.filing_revision.id'], name=op.f('fk_fact_source_revision_id_filing_revision'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_fact')),
    sa.UniqueConstraint('fact_hash', name=op.f('uq_fact_fact_hash')),
    schema='research'
    )
    op.create_index('ix_fact_cik_tag_end_filed', 'fact', ['cik', 'tag', 'end_date', 'filed_date'], unique=False, schema='research')
    op.create_table('source_event',
    sa.Column('account_id', sa.Uuid(), nullable=False),
    sa.Column('import_batch_id', sa.Uuid(), nullable=True),
    sa.Column('source_namespace', sa.String(length=64), nullable=False),
    sa.Column('external_id', sa.Text(), nullable=True),
    sa.Column('row_fingerprint', sa.String(length=64), nullable=False),
    sa.Column('occurrence', sa.Integer(), server_default='1', nullable=False),
    sa.Column('booked_date', sa.Date(), nullable=False),
    sa.Column('event_type', sa.String(length=32), nullable=False),
    sa.Column('canonical_payload', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('occurrence >= 1', name=op.f('ck_source_event_occurrence_positive')),
    sa.ForeignKeyConstraint(['workspace_id', 'account_id'], ['private.account.workspace_id', 'private.account.id'], name=op.f('fk_source_event_workspace_id_account_id_account'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'import_batch_id'], ['private.import_batch.workspace_id', 'private.import_batch.id'], name=op.f('fk_source_event_workspace_id_import_batch_id_import_batch'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_source_event_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_source_event')),
    sa.UniqueConstraint('workspace_id', 'account_id', 'row_fingerprint', 'occurrence', name='uq_source_event_account_fingerprint_occurrence'),
    sa.UniqueConstraint('workspace_id', 'account_id', 'source_namespace', 'external_id', name='uq_source_event_account_namespace_external_id'),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_source_event_workspace_id_id')),
    schema='private'
    )
    op.create_index('ix_source_event_ws_account_booked', 'source_event', ['workspace_id', 'account_id', 'booked_date'], unique=False, schema='private')
    op.create_table('staged_row',
    sa.Column('batch_id', sa.Uuid(), nullable=False),
    sa.Column('row_number', sa.Integer(), nullable=False),
    sa.Column('raw_payload_ref', sa.Text(), nullable=True),
    sa.Column('normalized', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('fingerprint', sa.String(length=64), nullable=True),
    sa.Column('external_id', sa.Text(), nullable=True),
    sa.Column('status', sa.String(length=32), server_default='pending', nullable=False),
    sa.Column('error_code', sa.String(length=64), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint('row_number >= 1', name=op.f('ck_staged_row_row_number_positive')),
    sa.ForeignKeyConstraint(['workspace_id', 'batch_id'], ['private.import_batch.workspace_id', 'private.import_batch.id'], name=op.f('fk_staged_row_workspace_id_batch_id_import_batch'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_staged_row_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_staged_row')),
    sa.UniqueConstraint('batch_id', 'row_number', name=op.f('uq_staged_row_batch_id_row_number')),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_staged_row_workspace_id_id')),
    schema='private'
    )
    op.create_index('ix_staged_row_batch_status', 'staged_row', ['batch_id', 'status'], unique=False, schema='private')
    op.create_table('citation',
    sa.Column('run_id', sa.Uuid(), nullable=False),
    sa.Column('claim_id', sa.String(length=64), nullable=False),
    sa.Column('source_kind', sa.String(length=32), nullable=False),
    sa.Column('filing_revision_id', sa.Uuid(), nullable=True),
    sa.Column('chunk_id', sa.Uuid(), nullable=True),
    sa.Column('fact_id', sa.Uuid(), nullable=True),
    sa.Column('series_id', sa.String(length=64), nullable=True),
    sa.Column('observation_date', sa.Date(), nullable=True),
    sa.Column('source_url', sa.Text(), nullable=True),
    sa.Column('quoted_span', sa.Text(), nullable=True),
    sa.Column('span_start', sa.Integer(), nullable=True),
    sa.Column('span_end', sa.Integer(), nullable=True),
    sa.Column('retrieval_date', sa.Date(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.CheckConstraint('filing_revision_id IS NOT NULL OR chunk_id IS NOT NULL OR fact_id IS NOT NULL OR series_id IS NOT NULL', name=op.f('ck_citation_has_source')),
    sa.CheckConstraint('span_start IS NULL OR (span_start >= 0 AND span_end >= span_start)', name=op.f('ck_citation_span_order')),
    sa.ForeignKeyConstraint(['chunk_id'], ['research.chunk.id'], name=op.f('fk_citation_chunk_id_chunk'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['fact_id'], ['research.fact.id'], name=op.f('fk_citation_fact_id_fact'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['filing_revision_id'], ['research.filing_revision.id'], name=op.f('fk_citation_filing_revision_id_filing_revision'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['run_id'], ['research.research_run.id'], name=op.f('fk_citation_run_id_research_run'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['series_id'], ['research.macro_series.series_id'], name=op.f('fk_citation_series_id_macro_series'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_citation')),
    schema='research'
    )
    op.create_index('ix_citation_run_id', 'citation', ['run_id'], unique=False, schema='research')
    op.create_table('balance_snapshot',
    sa.Column('account_id', sa.Uuid(), nullable=False),
    sa.Column('as_of_date', sa.Date(), nullable=False),
    sa.Column('kind', sa.String(length=16), server_default='closing', nullable=False),
    sa.Column('signed_amount_native', sa.Numeric(precision=24, scale=8), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('source_event_id', sa.Uuid(), nullable=True),
    sa.Column('source_file_id', sa.Uuid(), nullable=True),
    sa.Column('imported_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('quality', sa.String(length=32), server_default='reported', nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint('source_event_id IS NOT NULL OR source_file_id IS NOT NULL', name=op.f('ck_balance_snapshot_has_source')),
    sa.ForeignKeyConstraint(['currency'], ['market.currency.code'], name=op.f('fk_balance_snapshot_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'account_id'], ['private.account.workspace_id', 'private.account.id'], name=op.f('fk_balance_snapshot_workspace_id_account_id_account'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'source_event_id'], ['private.source_event.workspace_id', 'private.source_event.id'], name=op.f('fk_balance_snapshot_workspace_id_source_event_id_source_event'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'source_file_id'], ['private.source_file.workspace_id', 'private.source_file.id'], name=op.f('fk_balance_snapshot_workspace_id_source_file_id_source_file'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_balance_snapshot_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_balance_snapshot')),
    sa.UniqueConstraint('account_id', 'currency', 'as_of_date', 'kind', 'source_event_id', name='uq_balance_snapshot_account_ccy_date_kind_event'),
    sa.UniqueConstraint('account_id', 'currency', 'as_of_date', 'kind', 'source_file_id', name='uq_balance_snapshot_account_ccy_date_kind_file'),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_balance_snapshot_workspace_id_id')),
    schema='private'
    )
    op.create_table('broker_event',
    sa.Column('source_event_id', sa.Uuid(), nullable=False),
    sa.Column('instrument_id', sa.Uuid(), nullable=True),
    sa.Column('account_id', sa.Uuid(), nullable=False),
    sa.Column('kind', sa.String(length=32), nullable=False),
    sa.Column('trade_date', sa.Date(), nullable=False),
    sa.Column('settle_date', sa.Date(), nullable=True),
    sa.Column('quantity', sa.Numeric(precision=28, scale=12), nullable=True),
    sa.Column('execution_price', sa.Numeric(precision=28, scale=12), nullable=True),
    sa.Column('trade_currency', sa.String(length=3), nullable=False),
    sa.Column('proceeds', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('fee', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('fee_currency', sa.String(length=3), nullable=True),
    sa.Column('external_trade_id', sa.Text(), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint('execution_price IS NULL OR execution_price > 0', name=op.f('ck_broker_event_price_positive')),
    sa.CheckConstraint('fee IS NULL OR fee_currency IS NOT NULL', name=op.f('ck_broker_event_fee_has_currency')),
    sa.CheckConstraint('settle_date IS NULL OR settle_date >= trade_date', name=op.f('ck_broker_event_settle_order')),
    sa.ForeignKeyConstraint(['fee_currency'], ['market.currency.code'], name=op.f('fk_broker_event_fee_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['instrument_id'], ['private.instrument.id'], name=op.f('fk_broker_event_instrument_id_instrument'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['trade_currency'], ['market.currency.code'], name=op.f('fk_broker_event_trade_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'account_id'], ['private.account.workspace_id', 'private.account.id'], name=op.f('fk_broker_event_workspace_id_account_id_account'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'source_event_id'], ['private.source_event.workspace_id', 'private.source_event.id'], name=op.f('fk_broker_event_workspace_id_source_event_id_source_event'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_broker_event_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_broker_event')),
    sa.UniqueConstraint('workspace_id', 'account_id', 'kind', 'external_trade_id', name=op.f('uq_broker_event_workspace_id_account_id_kind_external_trade_id')),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_broker_event_workspace_id_id')),
    schema='private'
    )
    op.create_table('category_feedback',
    sa.Column('event_id', sa.Uuid(), nullable=False),
    sa.Column('proposed_category', sa.Uuid(), nullable=True),
    sa.Column('user_category', sa.Uuid(), nullable=True),
    sa.Column('method', sa.String(length=32), nullable=False),
    sa.Column('model_version', sa.String(length=64), nullable=True),
    sa.Column('confidence', sa.Numeric(precision=5, scale=4), nullable=True),
    sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('confidence IS NULL OR (confidence >= 0 AND confidence <= 1)', name=op.f('ck_category_feedback_confidence_range')),
    sa.ForeignKeyConstraint(['workspace_id', 'event_id'], ['private.source_event.workspace_id', 'private.source_event.id'], name=op.f('fk_category_feedback_workspace_id_event_id_source_event'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'proposed_category'], ['private.category.workspace_id', 'private.category.id'], name=op.f('fk_category_feedback_workspace_id_proposed_category_category'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'user_category'], ['private.category.workspace_id', 'private.category.id'], name=op.f('fk_category_feedback_workspace_id_user_category_category'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_category_feedback_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_category_feedback')),
    schema='private'
    )
    op.create_table('journal_entry',
    sa.Column('effective_date', sa.Date(), nullable=False),
    sa.Column('type', sa.String(length=32), nullable=False),
    sa.Column('status', sa.Enum('draft', 'posted', 'reversed', name='status', native_enum=False, create_constraint=True, length=32), server_default='draft', nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('source_event_id', sa.Uuid(), nullable=True),
    sa.Column('reversal_of', sa.Uuid(), nullable=True),
    sa.Column('policy_version', sa.String(length=32), nullable=False),
    sa.Column('posted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("(status = 'draft') = (posted_at IS NULL)", name=op.f('ck_journal_entry_posted_at_matches_status')),
    sa.CheckConstraint('reversal_of IS NULL OR reversal_of <> id', name=op.f('ck_journal_entry_not_self_reversal')),
    sa.ForeignKeyConstraint(['workspace_id', 'reversal_of'], ['private.journal_entry.workspace_id', 'private.journal_entry.id'], name=op.f('fk_journal_entry_workspace_id_reversal_of_journal_entry'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'source_event_id'], ['private.source_event.workspace_id', 'private.source_event.id'], name=op.f('fk_journal_entry_workspace_id_source_event_id_source_event'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_journal_entry_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_journal_entry')),
    sa.UniqueConstraint('reversal_of', name=op.f('uq_journal_entry_reversal_of')),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_journal_entry_workspace_id_id')),
    schema='private'
    )
    op.create_index('ix_journal_entry_ws_effective_date_status', 'journal_entry', ['workspace_id', 'effective_date', 'status'], unique=False, schema='private')
    op.create_table('cost_lot',
    sa.Column('account_id', sa.Uuid(), nullable=False),
    sa.Column('instrument_id', sa.Uuid(), nullable=False),
    sa.Column('opening_trade_id', sa.Uuid(), nullable=True),
    sa.Column('acquired_date', sa.Date(), nullable=True),
    sa.Column('original_quantity', sa.Numeric(precision=28, scale=12), nullable=False),
    sa.Column('remaining_quantity', sa.Numeric(precision=28, scale=12), nullable=False),
    sa.Column('cost_native', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('cost_book', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('basis_quality', sa.String(length=32), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint('cost_native IS NULL OR cost_native >= 0', name=op.f('ck_cost_lot_cost_nonnegative')),
    sa.CheckConstraint('original_quantity > 0', name=op.f('ck_cost_lot_original_quantity_positive')),
    sa.CheckConstraint('remaining_quantity >= 0 AND remaining_quantity <= original_quantity', name=op.f('ck_cost_lot_remaining_quantity_range')),
    sa.ForeignKeyConstraint(['currency'], ['market.currency.code'], name=op.f('fk_cost_lot_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['instrument_id'], ['private.instrument.id'], name=op.f('fk_cost_lot_instrument_id_instrument'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'account_id'], ['private.account.workspace_id', 'private.account.id'], name=op.f('fk_cost_lot_workspace_id_account_id_account'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'opening_trade_id'], ['private.broker_event.workspace_id', 'private.broker_event.id'], name=op.f('fk_cost_lot_workspace_id_opening_trade_id_broker_event'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_cost_lot_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_cost_lot')),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_cost_lot_workspace_id_id')),
    schema='private'
    )
    op.create_table('entry_source',
    sa.Column('entry_id', sa.Uuid(), nullable=False),
    sa.Column('source_event_id', sa.Uuid(), nullable=False),
    sa.Column('role', sa.String(length=32), server_default='primary', nullable=False),
    sa.Column('active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.ForeignKeyConstraint(['workspace_id', 'entry_id'], ['private.journal_entry.workspace_id', 'private.journal_entry.id'], name=op.f('fk_entry_source_workspace_id_entry_id_journal_entry'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'source_event_id'], ['private.source_event.workspace_id', 'private.source_event.id'], name=op.f('fk_entry_source_workspace_id_source_event_id_source_event'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_entry_source_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('entry_id', 'source_event_id', name=op.f('pk_entry_source')),
    schema='private'
    )
    op.create_index('uq_entry_source_active_allocation', 'entry_source', ['workspace_id', 'source_event_id'], unique=True, schema='private', postgresql_where=sa.text("active AND role <> 'split'"))
    op.create_table('posting',
    sa.Column('entry_id', sa.Uuid(), nullable=False),
    sa.Column('account_id', sa.Uuid(), nullable=False),
    sa.Column('category_id', sa.Uuid(), nullable=True),
    sa.Column('signed_amount_native', sa.Numeric(precision=24, scale=8), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('signed_amount_book', sa.Numeric(precision=24, scale=8), nullable=False),
    sa.Column('book_currency', sa.String(length=3), nullable=False),
    sa.Column('fx_rate_id', sa.Uuid(), nullable=True),
    sa.Column('rate_used', sa.Numeric(precision=28, scale=12), nullable=False),
    sa.Column('instrument_id', sa.Uuid(), nullable=True),
    sa.Column('signed_quantity', sa.Numeric(precision=28, scale=12), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint('(instrument_id IS NULL) = (signed_quantity IS NULL)', name=op.f('ck_posting_instrument_quantity')),
    sa.CheckConstraint('currency <> book_currency OR (signed_amount_book = signed_amount_native AND rate_used = 1)', name=op.f('ck_posting_same_currency_identity')),
    sa.CheckConstraint('rate_used > 0', name=op.f('ck_posting_rate_positive')),
    sa.CheckConstraint('sign(signed_amount_native) = sign(signed_amount_book)', name=op.f('ck_posting_same_sign')),
    sa.CheckConstraint('signed_amount_book <> 0', name=op.f('ck_posting_book_nonzero')),
    sa.CheckConstraint('signed_amount_native <> 0', name=op.f('ck_posting_native_nonzero')),
    sa.CheckConstraint('signed_quantity IS NULL OR signed_quantity <> 0', name=op.f('ck_posting_quantity_nonzero')),
    sa.ForeignKeyConstraint(['book_currency'], ['market.currency.code'], name=op.f('fk_posting_book_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['currency'], ['market.currency.code'], name=op.f('fk_posting_currency_currency'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['fx_rate_id'], ['market.fx_rate.id'], name=op.f('fk_posting_fx_rate_id_fx_rate'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['instrument_id'], ['private.instrument.id'], name=op.f('fk_posting_instrument_id_instrument'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'account_id'], ['private.account.workspace_id', 'private.account.id'], name=op.f('fk_posting_workspace_id_account_id_account'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'category_id'], ['private.category.workspace_id', 'private.category.id'], name=op.f('fk_posting_workspace_id_category_id_category'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'entry_id'], ['private.journal_entry.workspace_id', 'private.journal_entry.id'], name=op.f('fk_posting_workspace_id_entry_id_journal_entry'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_posting_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_posting')),
    schema='private'
    )
    op.create_index('ix_posting_entry_id', 'posting', ['entry_id'], unique=False, schema='private')
    op.create_index('ix_posting_ws_account_entry', 'posting', ['workspace_id', 'account_id', 'entry_id'], unique=False, schema='private')
    op.create_table('transfer_match',
    sa.Column('event_a', sa.Uuid(), nullable=False),
    sa.Column('event_b', sa.Uuid(), nullable=False),
    sa.Column('match_score', sa.Numeric(precision=5, scale=4), nullable=False),
    sa.Column('status', sa.Enum('proposed', 'confirmed', 'rejected', name='status', native_enum=False, create_constraint=True, length=32), server_default='proposed', nullable=False),
    sa.Column('confirmed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('entry_id', sa.Uuid(), nullable=True),
    sa.Column('evidence', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint("(status = 'confirmed') = (confirmed_at IS NOT NULL)", name=op.f('ck_transfer_match_confirmed_at_status')),
    sa.CheckConstraint('event_a <> event_b', name=op.f('ck_transfer_match_distinct_events')),
    sa.CheckConstraint('match_score >= 0 AND match_score <= 1', name=op.f('ck_transfer_match_score_range')),
    sa.ForeignKeyConstraint(['workspace_id', 'entry_id'], ['private.journal_entry.workspace_id', 'private.journal_entry.id'], name=op.f('fk_transfer_match_workspace_id_entry_id_journal_entry'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'event_a'], ['private.source_event.workspace_id', 'private.source_event.id'], name=op.f('fk_transfer_match_workspace_id_event_a_source_event'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'event_b'], ['private.source_event.workspace_id', 'private.source_event.id'], name=op.f('fk_transfer_match_workspace_id_event_b_source_event'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_transfer_match_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_transfer_match')),
    sa.UniqueConstraint('workspace_id', 'id', name=op.f('uq_transfer_match_workspace_id_id')),
    schema='private'
    )
    op.create_index('uq_transfer_match_confirmed_event_a', 'transfer_match', ['event_a'], unique=True, schema='private', postgresql_where=sa.text("status = 'confirmed'"))
    op.create_index('uq_transfer_match_confirmed_event_b', 'transfer_match', ['event_b'], unique=True, schema='private', postgresql_where=sa.text("status = 'confirmed'"))
    op.create_table('lot_disposal',
    sa.Column('lot_id', sa.Uuid(), nullable=False),
    sa.Column('closing_trade_id', sa.Uuid(), nullable=False),
    sa.Column('quantity', sa.Numeric(precision=28, scale=12), nullable=False),
    sa.Column('proceeds_native', sa.Numeric(precision=24, scale=8), nullable=False),
    sa.Column('allocated_cost_native', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('fee_native', sa.Numeric(precision=24, scale=8), server_default='0', nullable=False),
    sa.Column('proceeds_book', sa.Numeric(precision=24, scale=8), nullable=True),
    sa.Column('policy_version', sa.String(length=32), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('workspace_id', sa.Uuid(), nullable=False),
    sa.CheckConstraint('quantity > 0', name=op.f('ck_lot_disposal_quantity_positive')),
    sa.ForeignKeyConstraint(['workspace_id', 'closing_trade_id'], ['private.broker_event.workspace_id', 'private.broker_event.id'], name=op.f('fk_lot_disposal_workspace_id_closing_trade_id_broker_event'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id', 'lot_id'], ['private.cost_lot.workspace_id', 'private.cost_lot.id'], name=op.f('fk_lot_disposal_workspace_id_lot_id_cost_lot'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['private.workspace.id'], name=op.f('fk_lot_disposal_workspace_id_workspace'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_lot_disposal')),
    schema='private'
    )
    # ### end Alembic commands ###
    op.execute(CURRENCY_SEED)
    for statement in FUNCTIONS + TRIGGERS:
        op.execute(statement)


def downgrade() -> None:
    # Triggers are dropped with their tables; functions and schemas explicitly afterwards.
    # ### commands auto generated by Alembic - please adjust! ###
    op.drop_table('lot_disposal', schema='private')
    op.drop_index('uq_transfer_match_confirmed_event_b', table_name='transfer_match', schema='private', postgresql_where=sa.text("status = 'confirmed'"))
    op.drop_index('uq_transfer_match_confirmed_event_a', table_name='transfer_match', schema='private', postgresql_where=sa.text("status = 'confirmed'"))
    op.drop_table('transfer_match', schema='private')
    op.drop_index('ix_posting_ws_account_entry', table_name='posting', schema='private')
    op.drop_index('ix_posting_entry_id', table_name='posting', schema='private')
    op.drop_table('posting', schema='private')
    op.drop_index('uq_entry_source_active_allocation', table_name='entry_source', schema='private', postgresql_where=sa.text("active AND role <> 'split'"))
    op.drop_table('entry_source', schema='private')
    op.drop_table('cost_lot', schema='private')
    op.drop_index('ix_journal_entry_ws_effective_date_status', table_name='journal_entry', schema='private')
    op.drop_table('journal_entry', schema='private')
    op.drop_table('category_feedback', schema='private')
    op.drop_table('broker_event', schema='private')
    op.drop_table('balance_snapshot', schema='private')
    op.drop_index('ix_citation_run_id', table_name='citation', schema='research')
    op.drop_table('citation', schema='research')
    op.drop_index('ix_staged_row_batch_status', table_name='staged_row', schema='private')
    op.drop_table('staged_row', schema='private')
    op.drop_index('ix_source_event_ws_account_booked', table_name='source_event', schema='private')
    op.drop_table('source_event', schema='private')
    op.drop_index('ix_fact_cik_tag_end_filed', table_name='fact', schema='research')
    op.drop_table('fact', schema='research')
    op.drop_index('ix_chunk_search_vector', table_name='chunk', schema='research', postgresql_using='gin')
    op.drop_table('chunk', schema='research')
    op.drop_index('ix_valuation_item_run_id', table_name='valuation_item', schema='private')
    op.drop_table('valuation_item', schema='private')
    op.drop_table('position_snapshot', schema='private')
    op.drop_table('import_batch', schema='private')
    op.drop_table('filing_revision', schema='research')
    op.drop_index('ix_valuation_run_ws_as_of', table_name='valuation_run', schema='private')
    op.drop_table('valuation_run', schema='private')
    op.drop_table('source_file', schema='private')
    op.drop_index('uq_instrument_identifier_current', table_name='instrument_identifier', schema='private', postgresql_where=sa.text('valid_to IS NULL'))
    op.drop_index(op.f('ix_instrument_identifier_instrument_id'), table_name='instrument_identifier', schema='private')
    op.drop_table('instrument_identifier', schema='private')
    op.drop_table('import_profile', schema='private')
    op.drop_table('category', schema='private')
    op.drop_table('audit_event', schema='private')
    op.drop_table('account', schema='private')
    op.drop_index('ix_job_state_next_run_at', table_name='job', schema='ops')
    op.drop_table('job', schema='ops')
    op.drop_index('ix_security_price_instrument_date_desc', table_name='security_price', schema='market')
    op.drop_table('security_price', schema='market')
    op.drop_table('macro_observation', schema='research')
    op.drop_index('ix_filing_cik_filed_date', table_name='filing', schema='research')
    op.drop_table('filing', schema='research')
    op.drop_table('workspace', schema='private')
    op.drop_table('instrument', schema='private')
    op.drop_index('ix_fx_rate_pair_date_desc', table_name='fx_rate', schema='market')
    op.drop_table('fx_rate', schema='market')
    op.drop_table('research_run', schema='research')
    op.drop_table('macro_series', schema='research')
    op.drop_table('issuer', schema='research')
    op.drop_table('currency', schema='market')
    # ### end Alembic commands ###
    for signature in FUNCTION_SIGNATURES:
        op.execute(f'DROP FUNCTION IF EXISTS {signature}')
    for schema in reversed(SCHEMAS):
        op.execute(f'DROP SCHEMA IF EXISTS {schema}')
