"""Model registry: importing this module registers every table on ``Base.metadata``.

Alembic's ``env.py`` and schema tests import it. Add new model modules here.
"""

from __future__ import annotations

from app.auth.models import AuthSession, OwnerAccount
from app.core.base import Base
from app.core.models import AuditEvent, Currency, Workspace
from app.ingestion.models import ImportBatch, ImportProfile, SourceEvent, SourceFile, StagedRow
from app.intelligence.models import CategoryFeedback, CategoryRule
from app.jobs.models import Job
from app.ledger.models import (
    Account,
    BalanceSnapshot,
    Category,
    EntrySource,
    JournalEntry,
    Posting,
    TransferMatch,
)
from app.market_data.models import FxRate, SecurityPrice
from app.portfolio.models import (
    BrokerEvent,
    CostLot,
    Instrument,
    InstrumentIdentifier,
    LotDisposal,
    PositionSnapshot,
    ValuationItem,
    ValuationRun,
)
from app.research.models import (
    Chunk,
    Citation,
    Fact,
    Filing,
    FilingRevision,
    Issuer,
    MacroObservation,
    MacroSeries,
    ResearchRun,
    SourceCache,
    Watchlist,
)

metadata = Base.metadata

__all__ = [
    "Account",
    "AuditEvent",
    "AuthSession",
    "BalanceSnapshot",
    "Base",
    "BrokerEvent",
    "Category",
    "CategoryFeedback",
    "CategoryRule",
    "Chunk",
    "Citation",
    "CostLot",
    "Currency",
    "EntrySource",
    "Fact",
    "Filing",
    "FilingRevision",
    "FxRate",
    "ImportBatch",
    "ImportProfile",
    "Instrument",
    "InstrumentIdentifier",
    "Issuer",
    "Job",
    "JournalEntry",
    "LotDisposal",
    "MacroObservation",
    "MacroSeries",
    "OwnerAccount",
    "PositionSnapshot",
    "Posting",
    "ResearchRun",
    "SecurityPrice",
    "SourceCache",
    "SourceEvent",
    "SourceFile",
    "StagedRow",
    "TransferMatch",
    "ValuationItem",
    "ValuationRun",
    "Watchlist",
    "Workspace",
    "metadata",
]
