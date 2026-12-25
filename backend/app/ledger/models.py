"""Ledger tables: accounts, categories, journal entries, postings, transfers, balances.

DB-level invariants (initial migration, PL/pgSQL):

* posted/reversed entries have >= 2 postings and ``sum(signed_amount_book) = 0`` exactly
  (deferred constraint trigger, checked at commit);
* postings may only be added/changed/removed while their entry is ``draft``;
* posted entries are immutable except the status-only ``posted -> reversed`` transition;
* posting currency must match the account denomination (when the account has one) and
  ``book_currency`` must equal the workspace book currency;
* all of the above can be bypassed only by a coordinated purge, i.e. a transaction-local
  ``SET LOCAL app.allow_purge = 'on'`` (see ``app.core.db.enable_coordinated_purge``).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.base import (
    CURRENCY,
    MARKET,
    MONEY,
    PRIVATE,
    QUANTITY,
    RATE,
    TIMESTAMPTZ,
    Base,
    CreatedAtMixin,
    UUIDPrimaryKeyMixin,
    WorkspaceScopedMixin,
    str_enum,
    ws_fk,
)
from app.ledger.enums import (
    AccountStatus,
    AccountType,
    EntryStatus,
    TransferMatchStatus,
)

_CURRENCY_FK = f"{MARKET}.currency.code"


class Account(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, CreatedAtMixin, Base):
    """Ledger account. ``label``/``institution_alias`` are aliases, never raw account numbers.

    ``currency`` is the single denomination of cash/credit/broker-cash accounts; NULL means the
    account accepts postings in any currency (e.g. income/expense/equity accounts).
    """

    __tablename__ = "account"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        UniqueConstraint("workspace_id", "label"),
        CheckConstraint("length(btrim(label)) > 0", name="label_not_blank"),
        CheckConstraint(
            "subtype NOT IN ('checking', 'savings', 'cash', 'credit_card', 'broker_cash')"
            " OR currency IS NOT NULL",
            name="cash_account_has_currency",
        ),
        {"schema": PRIVATE},
    )

    label: Mapped[str] = mapped_column(Text, nullable=False)
    institution_alias: Mapped[str | None] = mapped_column(Text)
    type: Mapped[AccountType] = mapped_column(str_enum(AccountType, "type"), nullable=False)
    subtype: Mapped[str] = mapped_column(String(32), nullable=False)
    currency: Mapped[str | None] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT")
    )
    status: Mapped[AccountStatus] = mapped_column(
        str_enum(AccountStatus, "status"), nullable=False, server_default=AccountStatus.ACTIVE
    )


class Category(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    """Hierarchical spending/income category; names unique per parent (root included)."""

    __tablename__ = "category"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        UniqueConstraint("workspace_id", "parent_id", "name", postgresql_nulls_not_distinct=True),
        ws_fk("parent_id", "category"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="not_own_parent"),
        CheckConstraint("length(btrim(name)) > 0", name="name_not_blank"),
        {"schema": PRIVATE},
    )

    parent_id: Mapped[uuid.UUID | None] = mapped_column()
    name: Mapped[str] = mapped_column(Text, nullable=False)
    flow_group: Mapped[str] = mapped_column(String(32), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))


class JournalEntry(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, CreatedAtMixin, Base):
    """Double-entry journal entry. Create as ``draft``, add postings, then set ``posted``."""

    __tablename__ = "journal_entry"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        UniqueConstraint("reversal_of"),
        ws_fk("source_event_id", "source_event"),
        ws_fk("reversal_of", "journal_entry"),
        CheckConstraint("reversal_of IS NULL OR reversal_of <> id", name="not_self_reversal"),
        CheckConstraint(
            "(status = 'draft') = (posted_at IS NULL)", name="posted_at_matches_status"
        ),
        Index(
            "ix_journal_entry_ws_effective_date_status", "workspace_id", "effective_date", "status"
        ),
        {"schema": PRIVATE},
    )

    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[EntryStatus] = mapped_column(
        str_enum(EntryStatus, "status"), nullable=False, server_default=EntryStatus.DRAFT
    )
    description: Mapped[str | None] = mapped_column(Text)
    source_event_id: Mapped[uuid.UUID | None] = mapped_column()
    reversal_of: Mapped[uuid.UUID | None] = mapped_column()
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    posted_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)

    postings: Mapped[list[Posting]] = relationship(
        back_populates="entry", passive_deletes="all", order_by="Posting.id"
    )


class EntrySource(WorkspaceScopedMixin, Base):
    """Links an entry to the source events it books. One active non-split allocation per event."""

    __tablename__ = "entry_source"
    __table_args__ = (
        ws_fk("entry_id", "journal_entry"),
        ws_fk("source_event_id", "source_event"),
        Index(
            "uq_entry_source_active_allocation",
            "workspace_id",
            "source_event_id",
            unique=True,
            postgresql_where=text("active AND role <> 'split'"),
        ),
        {"schema": PRIVATE},
    )

    entry_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    source_event_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False, server_default="primary")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))


class Posting(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    """One line of a journal entry. Amounts are debit-positive / credit-negative.

    ``signed_amount_book`` is the amount in the workspace's fixed book currency at the recorded
    ``rate_used`` (book per native unit); presentation FX is separate.
    """

    __tablename__ = "posting"
    __table_args__ = (
        ws_fk("entry_id", "journal_entry"),
        ws_fk("account_id", "account"),
        ws_fk("category_id", "category"),
        CheckConstraint("signed_amount_native <> 0", name="native_nonzero"),
        CheckConstraint("signed_amount_book <> 0", name="book_nonzero"),
        CheckConstraint("sign(signed_amount_native) = sign(signed_amount_book)", name="same_sign"),
        CheckConstraint("rate_used > 0", name="rate_positive"),
        CheckConstraint(
            "currency <> book_currency OR (signed_amount_book = signed_amount_native"
            " AND rate_used = 1)",
            name="same_currency_identity",
        ),
        CheckConstraint(
            "(instrument_id IS NULL) = (signed_quantity IS NULL)", name="instrument_quantity"
        ),
        CheckConstraint("signed_quantity IS NULL OR signed_quantity <> 0", name="quantity_nonzero"),
        Index("ix_posting_ws_account_entry", "workspace_id", "account_id", "entry_id"),
        Index("ix_posting_entry_id", "entry_id"),
        {"schema": PRIVATE},
    )

    entry_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    category_id: Mapped[uuid.UUID | None] = mapped_column()
    signed_amount_native: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT"), nullable=False
    )
    signed_amount_book: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    book_currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT"), nullable=False
    )
    fx_rate_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{MARKET}.fx_rate.id", ondelete="RESTRICT")
    )
    rate_used: Mapped[Decimal] = mapped_column(RATE, nullable=False)
    instrument_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{PRIVATE}.instrument.id", ondelete="RESTRICT")
    )
    signed_quantity: Mapped[Decimal | None] = mapped_column(QUANTITY)

    entry: Mapped[JournalEntry] = relationship(back_populates="postings")


class TransferMatch(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    """Candidate/confirmed pairing of two source events as one internal transfer.

    An event may appear in many ``proposed`` matches but in at most one ``confirmed`` match
    (on either side; enforced by partial unique indexes plus a trigger).
    """

    __tablename__ = "transfer_match"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        ws_fk("event_a", "source_event"),
        ws_fk("event_b", "source_event"),
        ws_fk("entry_id", "journal_entry"),
        CheckConstraint("event_a <> event_b", name="distinct_events"),
        CheckConstraint("match_score >= 0 AND match_score <= 1", name="score_range"),
        CheckConstraint(
            "(status = 'confirmed') = (confirmed_at IS NOT NULL)", name="confirmed_at_status"
        ),
        Index(
            "uq_transfer_match_confirmed_event_a",
            "event_a",
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
        ),
        Index(
            "uq_transfer_match_confirmed_event_b",
            "event_b",
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
        ),
        {"schema": PRIVATE},
    )

    event_a: Mapped[uuid.UUID] = mapped_column(nullable=False)
    event_b: Mapped[uuid.UUID] = mapped_column(nullable=False)
    match_score: Mapped[Decimal] = mapped_column(Numeric(5, 4), nullable=False)
    status: Mapped[TransferMatchStatus] = mapped_column(
        str_enum(TransferMatchStatus, "status"),
        nullable=False,
        server_default=TransferMatchStatus.PROPOSED,
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    entry_id: Mapped[uuid.UUID | None] = mapped_column()
    evidence: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


class BalanceSnapshot(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    """Statement/provider balance for reconciliation. Liabilities are credit-negative."""

    __tablename__ = "balance_snapshot"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        ws_fk("account_id", "account"),
        ws_fk("source_event_id", "source_event"),
        ws_fk("source_file_id", "source_file"),
        CheckConstraint(
            "source_event_id IS NOT NULL OR source_file_id IS NOT NULL", name="has_source"
        ),
        UniqueConstraint(
            "account_id",
            "currency",
            "as_of_date",
            "kind",
            "source_file_id",
            name="uq_balance_snapshot_account_ccy_date_kind_file",
        ),
        UniqueConstraint(
            "account_id",
            "currency",
            "as_of_date",
            "kind",
            "source_event_id",
            name="uq_balance_snapshot_account_ccy_date_kind_event",
        ),
        {"schema": PRIVATE},
    )

    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, server_default="closing")
    signed_amount_native: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT"), nullable=False
    )
    source_event_id: Mapped[uuid.UUID | None] = mapped_column()
    source_file_id: Mapped[uuid.UUID | None] = mapped_column()
    imported_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=text("now()")
    )
    quality: Mapped[str] = mapped_column(String(32), nullable=False, server_default="reported")
