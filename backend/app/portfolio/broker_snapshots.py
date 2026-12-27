"""Reported positions and cash of a broker report: store them and compare with the ledger.

Reported ``position_snapshot`` and broker cash ``balance_snapshot`` rows are unique per source
file, so a repeated import is a no-op. Computed positions and ledger cash are then reconciled
against them (:mod:`app.portfolio.reconcile`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.ingestion.contracts import BrokerReport
from app.ingestion.contracts import PositionSnapshot as ReportedPosition
from app.ingestion.models import ImportBatch
from app.ledger import queries
from app.ledger.models import Account, BalanceSnapshot
from app.portfolio.broker_accounts import BrokerBook
from app.portfolio.lots import BASIS_UNKNOWN
from app.portfolio.models import BrokerEvent as BrokerEventRow
from app.portfolio.models import CostLot
from app.portfolio.models import PositionSnapshot as PositionSnapshotRow
from app.portfolio.reconcile import (
    PositionInput,
    ReconciliationItem,
    reconcile_cash,
    reconcile_position,
)

TRADE_KINDS = ("buy", "sell")


class BrokerSnapshots:
    def __init__(
        self,
        session: Session,
        batch: ImportBatch,
        report: BrokerReport,
        book: BrokerBook,
        instrument_ids: dict[str, uuid.UUID],
    ) -> None:
        self.session = session
        self.batch = batch
        self.report = report
        self.ws = batch.workspace_id
        self.book = book
        self.instrument_ids = instrument_ids

    def persist(self) -> None:
        for pos in self.report.positions:
            instrument_id = self.instrument_ids.get(pos.instrument_key)
            if instrument_id is None:
                continue
            account = self.book.security(pos.account_alias, pos.currency)
            self.session.execute(
                insert(PositionSnapshotRow)
                .values(
                    workspace_id=self.ws,
                    account_id=account.id,
                    instrument_id=instrument_id,
                    as_of_date=pos.as_of,
                    quantity=pos.quantity,
                    reported_price=pos.reported_price
                    if pos.reported_price is not None and pos.reported_price > 0
                    else None,
                    currency=pos.currency,
                    reported_market_value=pos.reported_market_value,
                    source_file_id=self.batch.file_id,
                    quality="reported",
                )
                .on_conflict_do_nothing(
                    constraint="uq_position_snapshot_account_instrument_date_file"
                )
            )
        for bal in self.report.balances:
            if bal.account_alias is None or bal.as_of is None or bal.kind == "running":
                continue
            cash = self.book.cash(bal.account_alias, bal.currency)
            self.session.execute(
                insert(BalanceSnapshot)
                .values(
                    workspace_id=self.ws,
                    account_id=cash.id,
                    as_of_date=bal.as_of,
                    kind=bal.kind,
                    signed_amount_native=bal.amount,
                    currency=bal.currency,
                    source_file_id=self.batch.file_id,
                    quality="reported",
                )
                .on_conflict_do_nothing(constraint="uq_balance_snapshot_account_ccy_date_kind_file")
            )
        self.session.flush()

    def _section_reported(self, section: str) -> bool:
        return section in self.report.sections_reported

    def reconcile_positions(
        self, traded: set[tuple[str, str, str]], blocked: Collection[tuple[str, str]]
    ) -> list[ReconciliationItem]:
        """``traded``: (alias, instrument key, currency) touched by this report's trades.
        ``blocked``: (alias, instrument key) with an unsupported corporate action."""
        positions_reported = self._section_reported("OpenPositions")
        reported: dict[tuple[str, str, str], ReportedPosition] = {
            (p.account_alias, p.instrument_key, p.currency): p for p in self.report.positions
        }
        items = []
        for alias, key, currency in sorted(set(reported) | traded):
            instrument_id = self.instrument_ids.get(key)
            if instrument_id is None:
                continue
            pos = reported.get((alias, key, currency))
            as_of = pos.as_of if pos else self.report.period_end
            security = self.book.security(alias, currency)
            prior = self.session.execute(
                select(PositionSnapshotRow.as_of_date, PositionSnapshotRow.quantity)
                .where(
                    PositionSnapshotRow.workspace_id == self.ws,
                    PositionSnapshotRow.account_id == security.id,
                    PositionSnapshotRow.instrument_id == instrument_id,
                    PositionSnapshotRow.source_file_id != self.batch.file_id,
                    PositionSnapshotRow.as_of_date
                    < (self.report.period_start or as_of or date.max),
                )
                .order_by(PositionSnapshotRow.as_of_date.desc())
                .limit(1)
            ).first()
            conds = [
                BrokerEventRow.workspace_id == self.ws,
                BrokerEventRow.instrument_id == instrument_id,
                BrokerEventRow.kind.in_(TRADE_KINDS),
                BrokerEventRow.trade_currency == currency,
                Account.institution_alias == alias,
            ]
            if prior is not None:
                conds.append(BrokerEventRow.trade_date > prior.as_of_date)
            if as_of is not None:
                conds.append(BrokerEventRow.trade_date <= as_of)
            executions = [
                q
                for q in self.session.scalars(
                    select(BrokerEventRow.quantity)
                    .join(
                        Account,
                        (Account.workspace_id == BrokerEventRow.workspace_id)
                        & (Account.id == BrokerEventRow.account_id),
                    )
                    .where(*conds)
                )
                if q is not None
            ]
            opening_unknown = bool(
                self.session.scalar(
                    select(func.count())
                    .select_from(CostLot)
                    .where(
                        CostLot.workspace_id == self.ws,
                        CostLot.account_id == security.id,
                        CostLot.instrument_id == instrument_id,
                        CostLot.basis_quality == BASIS_UNKNOWN,
                        CostLot.opening_trade_id.is_(None),
                    )
                )
            )
            items.append(
                reconcile_position(
                    PositionInput(
                        account_id=security.id,
                        instrument_id=instrument_id,
                        currency=currency,
                        as_of=as_of,
                        reported=pos.quantity if pos else None,
                        opening=prior.quantity if prior is not None else None,
                        executions=executions,
                        opening_unknown=opening_unknown and prior is None,
                        corporate_action_blocked=(alias, key) in blocked,
                        positions_reported=positions_reported,
                    )
                )
            )
        return items

    def reconcile_cash(
        self, touched: set[tuple[str, str]], pending: dict[uuid.UUID, Decimal]
    ) -> list[ReconciliationItem]:
        closing = {
            (b.account_alias, b.currency): b
            for b in self.report.balances
            if b.kind == "closing" and b.account_alias is not None
        }
        cash_reported = self._section_reported("CashReport")
        items = []
        for alias, currency in sorted(set(closing) | touched):
            bal = closing.get((alias, currency))
            cash = self.book.cash(alias, currency)
            as_of = bal.as_of if bal else self.report.period_end
            items.append(
                reconcile_cash(
                    account_id=cash.id,
                    currency=currency,
                    as_of=as_of,
                    reported=bal.amount if bal is not None and cash_reported else None,
                    ledger=queries.balance(self.session, self.ws, cash.id, through=as_of),
                    pending=pending.get(cash.id, Decimal(0)),
                )
            )
        return items
