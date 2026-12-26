"""Key uniqueness, workspace scoping and other DB-level rules. Synthetic data only."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.db import transaction
from app.core.models import AuditEvent, Workspace
from app.core.workspaces import create_workspace
from app.ingestion.models import ImportBatch, ImportProfile, SourceEvent, SourceFile, StagedRow
from app.jobs.models import Job
from app.ledger.enums import AccountType
from app.ledger.models import Account, Category, JournalEntry, Posting, TransferMatch
from app.market_data.models import FxRate, PriceKind, SecurityPrice
from app.portfolio.models import Instrument
from app.research.models import Chunk, Filing, FilingRevision, Issuer

pytestmark = pytest.mark.integration


def _constraint(exc: DBAPIError) -> str | None:
    return getattr(getattr(exc.orig, "diag", None), "constraint_name", None)


def _sha(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def _account(ws: uuid.UUID, label: str = "Synthetic checking", currency: str = "USD") -> Account:
    return Account(
        workspace_id=ws, label=label, type=AccountType.ASSET, subtype="checking", currency=currency
    )


def _event(ws: uuid.UUID, account: uuid.UUID, **kw: object) -> SourceEvent:
    values: dict[str, object] = {
        "workspace_id": ws,
        "account_id": account,
        "source_namespace": "synthetic_bank_csv",
        "row_fingerprint": _sha("row"),
        "booked_date": date(2026, 2, 1),
        "event_type": "card_purchase",
    }
    values.update(kw)
    return SourceEvent(**values)


def _expect_violation(
    factory: sessionmaker[Session], build: Callable[[Session], None], constraint: str
) -> None:
    with pytest.raises(IntegrityError) as excinfo, transaction(factory) as s:
        build(s)
        s.flush()
    assert _constraint(excinfo.value) == constraint


# --- workspace helper and core -----------------------------------------------------------


def test_create_workspace_writes_audit_event(session_factory: sessionmaker[Session]) -> None:
    with transaction(session_factory) as s:
        ws = create_workspace(s, name="  Synthetic household  ", home_currency="CRC")
    with session_factory() as s:
        stored = s.get_one(Workspace, ws.id)
        assert (stored.name, stored.home_currency, stored.book_currency) == (
            "Synthetic household",
            "CRC",
            "USD",
        )
        actions = s.scalars(select(AuditEvent.action).where(AuditEvent.workspace_id == ws.id)).all()
        assert actions == ["workspace.created"]


def test_create_workspace_validates_input(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as s:
        with pytest.raises(ValueError, match="unsupported_home_currency"):
            create_workspace(s, name="x", home_currency="EUR")
        with pytest.raises(ValueError, match="blank_workspace_name"):
            create_workspace(s, name="   ")


def test_workspace_book_currency_is_immutable(
    session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    with pytest.raises(IntegrityError) as excinfo, transaction(session_factory) as s:
        s.execute(
            update(Workspace).where(Workspace.id == new_workspace.id).values(book_currency="CRC")
        )
    assert _constraint(excinfo.value) == "workspace_book_currency_fixed"
    # Other workspace fields stay editable.
    with transaction(session_factory) as s:
        s.execute(update(Workspace).where(Workspace.id == new_workspace.id).values(name="Renamed"))


def test_unknown_currency_rejected(
    session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    _expect_violation(
        session_factory,
        lambda s: s.add(_account(new_workspace.id, currency="EUR")),
        "fk_account_currency_currency",
    )


def test_audit_events_are_append_only(
    session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    for stmt in (
        update(AuditEvent).where(AuditEvent.workspace_id == new_workspace.id).values(actor="x"),
        delete(AuditEvent).where(AuditEvent.workspace_id == new_workspace.id),
    ):
        with pytest.raises(IntegrityError) as excinfo, transaction(session_factory) as s:
            s.execute(stmt)
        assert _constraint(excinfo.value) == "append_only"


# --- uniqueness ----------------------------------------------------------------------------


def test_account_label_unique_per_workspace(
    session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    ws = new_workspace.id
    with transaction(session_factory) as s:
        s.add(_account(ws))
    _expect_violation(
        session_factory, lambda s: s.add(_account(ws)), "uq_account_workspace_id_label"
    )
    with transaction(session_factory) as s:  # same label in another workspace is fine
        other = create_workspace(s, name="Synthetic other")
        s.add(_account(other.id))


def test_category_names_unique_per_parent_including_root(
    session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    ws = new_workspace.id
    with transaction(session_factory) as s:
        root = Category(workspace_id=ws, name="Food", flow_group="consumption")
        s.add(root)
        s.flush()
        s.add(Category(workspace_id=ws, parent_id=root.id, name="Food", flow_group="consumption"))
        root_id = root.id
    _expect_violation(
        session_factory,
        lambda s: s.add(Category(workspace_id=ws, name="Food", flow_group="consumption")),
        "uq_category_workspace_id_parent_id_name",
    )
    _expect_violation(
        session_factory,
        lambda s: s.add(
            Category(workspace_id=ws, parent_id=root_id, name="Food", flow_group="consumption")
        ),
        "uq_category_workspace_id_parent_id_name",
    )


def test_source_file_and_import_batch_uniqueness(
    session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    ws = new_workspace.id

    def file_(s: Session) -> None:
        s.add(
            SourceFile(
                workspace_id=ws,
                source_type="bank_csv",
                content_sha256=_sha("file"),
                encrypted_blob_ref="blob/synthetic-1",
                byte_size=10,
            )
        )

    with transaction(session_factory) as s:
        file_(s)
        s.flush()
        file_id = s.scalars(select(SourceFile.id).where(SourceFile.workspace_id == ws)).one()
        s.add(ImportBatch(workspace_id=ws, file_id=file_id, parser_version="csv-1"))
    _expect_violation(session_factory, file_, "uq_source_file_workspace_id_content_sha256")
    # NULL profile_id still counts as the same batch key (NULLS NOT DISTINCT).
    _expect_violation(
        session_factory,
        lambda s: s.add(ImportBatch(workspace_id=ws, file_id=file_id, parser_version="csv-1")),
        "uq_import_batch_workspace_id_file_id_profile_id_parser_version",
    )
    with transaction(session_factory) as s:  # a new parser version is a new batch
        batch = ImportBatch(workspace_id=ws, file_id=file_id, parser_version="csv-2")
        s.add(batch)
        s.flush()
        s.add(StagedRow(workspace_id=ws, batch_id=batch.id, row_number=1))
        batch_id = batch.id
    _expect_violation(
        session_factory,
        lambda s: s.add(StagedRow(workspace_id=ws, batch_id=batch_id, row_number=1)),
        "uq_staged_row_batch_id_row_number",
    )


def test_import_profile_versions_are_immutable(
    session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    ws = new_workspace.id
    with transaction(session_factory) as s:
        profile = ImportProfile(
            workspace_id=ws,
            name="Synthetic bank",
            version=1,
            format="csv",
            configuration={"date_format": "%d/%m/%Y"},
        )
        s.add(profile)
        s.flush()
        profile_id = profile.id
    with pytest.raises(IntegrityError) as excinfo, transaction(session_factory) as s:
        s.execute(
            update(ImportProfile)
            .where(ImportProfile.id == profile_id)
            .values(configuration={"date_format": "%m/%d/%Y"})
        )
    assert _constraint(excinfo.value) == "import_profile_immutable"


def test_source_event_identity(
    session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    ws = new_workspace.id
    with transaction(session_factory) as s:
        acct = _account(ws)
        s.add(acct)
        s.flush()
        account_id = acct.id
        s.add(_event(ws, account_id, external_id="TXN-1", row_fingerprint=_sha("a")))
        # Legitimate repeat of an identical row: same fingerprint, next occurrence.
        s.add(_event(ws, account_id, row_fingerprint=_sha("b"), occurrence=1))
        s.add(_event(ws, account_id, row_fingerprint=_sha("b"), occurrence=2))
    _expect_violation(
        session_factory,
        lambda s: s.add(_event(ws, account_id, external_id="TXN-1", row_fingerprint=_sha("c"))),
        "uq_source_event_account_namespace_external_id",
    )
    _expect_violation(
        session_factory,
        lambda s: s.add(_event(ws, account_id, row_fingerprint=_sha("b"), occurrence=2)),
        "uq_source_event_account_fingerprint_occurrence",
    )


def test_market_data_keys_and_positivity(session_factory: sessionmaker[Session]) -> None:
    def fx(rate: str, revision: int = 1) -> Callable[[Session], None]:
        return lambda s: s.add(
            FxRate(
                base_currency="USD",
                quote_currency="CRC",
                rate_date=date(2026, 3, 2),
                price_kind=PriceKind.REFERENCE,
                rate=Decimal(rate),
                source=f"synthetic-{uuid.UUID(int=0)}",
                revision=revision,
            )
        )

    with transaction(session_factory) as s:
        fx("505.25")(s)
        fx("505.30", revision=2)(s)  # revisions never overwrite
    _expect_violation(session_factory, fx("505.25"), "uq_fx_rate_pair_date_kind_source_revision")
    _expect_violation(session_factory, fx("0", revision=3), "ck_fx_rate_rate_positive")

    with transaction(session_factory) as s:
        inst = Instrument(
            symbol=f"SYN{uuid.uuid4().hex[:6]}",
            exchange="SYNTH",
            name="Synthetic ETF",
            type="ETF",
            quote_currency="USD",
        )
        s.add(inst)
        s.flush()
        inst_id = inst.id

    def price(close: str) -> Callable[[Session], None]:
        return lambda s: s.add(
            SecurityPrice(
                instrument_id=inst_id,
                price_date=date(2026, 3, 2),
                currency="USD",
                close=Decimal(close),
                source="synthetic",
            )
        )

    with transaction(session_factory) as s:
        price("10.5")(s)
    _expect_violation(
        session_factory, price("10.5"), "uq_security_price_instrument_id_price_date_source_revision"
    )
    _expect_violation(session_factory, price("-1"), "ck_security_price_close_positive")


def test_job_idempotency_key_unique(session_factory: sessionmaker[Session]) -> None:
    key = f"synthetic-import:{uuid.uuid4()}"
    with transaction(session_factory) as s:
        s.add(Job(job_type="import.parse", idempotency_key=key))
    _expect_violation(
        session_factory,
        lambda s: s.add(Job(job_type="import.parse", idempotency_key=key)),
        "uq_job_idempotency_key",
    )


def test_confirmed_transfer_match_is_exclusive_per_event(
    session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    ws = new_workspace.id
    with transaction(session_factory) as s:
        acct = _account(ws)
        s.add(acct)
        s.flush()
        events = [_event(ws, acct.id, row_fingerprint=_sha(f"t{i}")) for i in range(3)]
        s.add_all(events)
        s.flush()
        a, b, c = (e.id for e in events)
        # Several proposals for the same event are fine.
        s.add(TransferMatch(workspace_id=ws, event_a=a, event_b=b, match_score=Decimal("0.9")))
        s.add(TransferMatch(workspace_id=ws, event_a=c, event_b=a, match_score=Decimal("0.5")))
        s.add(
            TransferMatch(
                workspace_id=ws,
                event_a=a,
                event_b=b,
                match_score=Decimal("0.9"),
                status="confirmed",
                confirmed_at=datetime(2026, 3, 1, tzinfo=UTC),
            )
        )
    _expect_violation(
        session_factory,
        lambda s: s.add(
            TransferMatch(
                workspace_id=ws,
                event_a=c,
                event_b=a,
                match_score=Decimal("0.5"),
                status="confirmed",
                confirmed_at=datetime(2026, 3, 1, tzinfo=UTC),
            )
        ),
        "transfer_match_event_exclusive",
    )


# --- workspace scoping ---------------------------------------------------------------------


def test_cross_workspace_references_rejected(session_factory: sessionmaker[Session]) -> None:
    with transaction(session_factory) as s:
        ws_a = create_workspace(s, name="Synthetic A").id
        ws_b = create_workspace(s, name="Synthetic B").id
        acct_b = _account(ws_b)
        s.add(acct_b)
        s.flush()
        account_b = acct_b.id
        entry_a = JournalEntry(
            workspace_id=ws_a,
            effective_date=date(2026, 1, 1),
            type="standard",
            policy_version="test",
        )
        s.add(entry_a)
        s.flush()
        entry_a_id = entry_a.id

    _expect_violation(
        session_factory,
        lambda s: s.add(_event(ws_a, account_b)),
        "fk_source_event_workspace_id_account_id_account",
    )
    _expect_violation(
        session_factory,
        lambda s: s.add(
            Posting(
                workspace_id=ws_a,
                entry_id=entry_a_id,
                account_id=account_b,
                signed_amount_native=Decimal(1),
                currency="USD",
                signed_amount_book=Decimal(1),
                book_currency="USD",
                rate_used=Decimal(1),
            )
        ),
        "fk_posting_workspace_id_account_id_account",
    )
    # A posting claiming workspace B cannot attach to workspace A's entry either.
    _expect_violation(
        session_factory,
        lambda s: s.add(
            Posting(
                workspace_id=ws_b,
                entry_id=entry_a_id,
                account_id=account_b,
                signed_amount_native=Decimal(1),
                currency="USD",
                signed_amount_book=Decimal(1),
                book_currency="USD",
                rate_used=Decimal(1),
            )
        ),
        "fk_posting_workspace_id_entry_id_journal_entry",
    )


# --- research -------------------------------------------------------------------------------


def test_chunk_search_vector_is_generated_and_searchable(
    session_factory: sessionmaker[Session],
) -> None:
    cik = f"{uuid.uuid4().int % 10**10:010d}"
    accession = f"{cik}-26-000001"
    with transaction(session_factory) as s:
        s.add(Issuer(cik=cik, name="Synthetic Issuer Inc."))
        s.flush()
        s.add(
            Filing(
                accession=accession,
                cik=cik,
                form="10-K",
                filed_date=date(2026, 2, 1),
                source_url="https://example.invalid/synthetic",
            )
        )
        s.flush()
        rev = FilingRevision(accession=accession, content_hash=_sha(accession))
        s.add(rev)
        s.flush()
        s.add(
            Chunk(
                filing_revision_id=rev.id,
                index_version="test-v1",
                section="Risk Factors",
                ordinal=0,
                text="Synthetic issuer revenue depends on widget manufacturing.",
                text_hash=_sha("chunk"),
                start_offset=0,
                end_offset=58,
            )
        )
    with session_factory() as s:
        hits = s.scalar(
            select(func.count())
            .select_from(Chunk)
            .where(
                Chunk.search_vector.op("@@")(func.plainto_tsquery("english", "widgets")),
                Chunk.filing_revision_id == rev.id,
            )
        )
        assert hits == 1
