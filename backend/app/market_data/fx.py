"""Pure FX lookup and conversion (blueprint 5.2 and 6; ADR-007: explicit actual vs reference FX).

No I/O: every function takes the observations it needs, so results are reproducible from a
versioned input snapshot.

Conventions
-----------
* A rate for pair ``BASE/QUOTE`` is *QUOTE units per 1 BASE*. ``USD/CRC`` = **CRC per USD**.
* Converting ``BASE -> QUOTE`` multiplies by the stored rate; ``QUOTE -> BASE`` divides by it.
  The same currency converts with factor 1 and needs no observation (``Derivation.IDENTITY``).
* A conversion never uses a pre-inverted rate: :func:`convert` divides by the *source* rate.
  When a caller asks for the opposite orientation, :class:`ResolvedRate` carries a derived
  inverse (``inverted=True``) *plus* the ``source_pair``/``source_rate`` it came from.
* **Reference vs actual are never mixed.** ``RateBasis.REFERENCE`` covers published rates
  (``buy``/``sell``/``mid``/``reference``); ``RateBasis.ACTUAL`` covers rates realized by an
  executed conversion (``actual``). A lookup is always for one basis.
* Reference preference on a date, across every source: ``reference`` > ``mid`` > midpoint of
  ``buy`` and ``sell`` published by the same source on the same date (``Derivation.MIDPOINT``).
  An explicit ``kind`` (e.g. ``sell``) bypasses the preference.
* **As-of:** the latest observation with ``rate_date <= as_of``. Future observations are never
  used, even when nothing older exists (that is :attr:`MissingReason.ONLY_FUTURE`).
* **Staleness:** ``age_days = as_of - rate_date`` in calendar days; the rate is ``stale`` when
  ``age_days > stale_after_days`` (default :data:`DEFAULT_STALE_AFTER_DAYS` = 5, configurable
  through ``Settings.fx_stale_after_days``). Stale rates are returned *and labeled*.
* **Missing** is an explicit :class:`FxMissing` result, never a zero rate or a zero amount.
* **Revisions:** only the highest revision of each ``(pair, date, kind, source)`` is used.
* Ties on the chosen date and kind: the stored orientation of the requested pair wins over the
  inverse pair, then the source name in ascending order (deterministic). So a ``reference`` rate
  stored as the inverse pair beats a ``mid`` stored as the requested pair.
* The ledger follows the same order, without the midpoint
  (:func:`app.market_data.fx_store.latest_stored_reference`).

Quantization (see also :mod:`app.core.money`)
---------------------------------------------
* Intermediate arithmetic uses ``DECIMAL_CONTEXT`` (38 significant digits, ROUND_HALF_EVEN).
* Converted amounts are quantized once to :data:`~app.core.money.MONEY_SCALE` (8 dp,
  ROUND_HALF_EVEN), the storage precision. Presentation rounding (2 dp) is the caller's job.
* Derived rates (inverse, buy/sell midpoint, executed gross/effective rate) are quantized to
  :data:`~app.core.money.RATE_SCALE` (12 dp, ROUND_HALF_EVEN).
* Round trip ``x -> y -> x'`` with one rate ``r`` (``BASE -> QUOTE -> BASE``) satisfies
  ``|x' - x| <= q/2 + q/(2r)`` with ``q = 10**-8``; the opposite trip satisfies
  ``|x' - x| <= q/2 + q*r/2`` (:func:`roundtrip_tolerance`).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from typing import Final

from app.core.money import DECIMAL_CONTEXT, MONEY_SCALE, RATE_SCALE, MoneyError, to_decimal
from app.market_data.models import PriceKind

DEFAULT_STALE_AFTER_DAYS: Final = 5

_MONEY_QUANTUM: Final = Decimal(1).scaleb(-MONEY_SCALE)
_RATE_QUANTUM: Final = Decimal(1).scaleb(-RATE_SCALE)


class RateBasis(StrEnum):
    """Published reference rates vs rates realized by an executed conversion."""

    REFERENCE = "reference"
    ACTUAL = "actual"


REFERENCE_KINDS: Final = frozenset(
    {PriceKind.BUY, PriceKind.SELL, PriceKind.MID, PriceKind.REFERENCE}
)
ACTUAL_KINDS: Final = frozenset({PriceKind.ACTUAL})


def basis_of(kind: PriceKind) -> RateBasis:
    return RateBasis.ACTUAL if kind in ACTUAL_KINDS else RateBasis.REFERENCE


def kinds_for(basis: RateBasis) -> frozenset[PriceKind]:
    return ACTUAL_KINDS if basis is RateBasis.ACTUAL else REFERENCE_KINDS


class Freshness(StrEnum):
    FRESH = "fresh"
    STALE = "stale"


class Derivation(StrEnum):
    IDENTITY = "identity"  # same currency, factor 1
    DIRECT = "direct"  # one stored observation
    MIDPOINT = "midpoint"  # (buy + sell) / 2 from one source and date


class MissingReason(StrEnum):
    NO_OBSERVATION = "no_observation"
    ONLY_FUTURE = "only_future_observations"
    NO_USABLE_OBSERVATION = "no_usable_observation"  # e.g. a buy without its sell


def quantize_rate(value: Decimal) -> Decimal:
    return value.quantize(_RATE_QUANTUM, rounding=ROUND_HALF_EVEN, context=DECIMAL_CONTEXT)


def quantize_amount(value: Decimal) -> Decimal:
    result = value.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_EVEN, context=DECIMAL_CONTEXT)
    return result + Decimal(0) if result.is_zero() else result  # normalize -0


def roundtrip_tolerance(rate: Decimal, *, base_first: bool = True) -> Decimal:
    """Worst-case error of converting there and back with one rate (8 dp quantization)."""
    half = _MONEY_QUANTUM / 2
    if base_first:
        return half + DECIMAL_CONTEXT.divide(half, rate)
    return half + DECIMAL_CONTEXT.multiply(half, rate)


@dataclass(frozen=True, slots=True)
class CurrencyPair:
    """``base/quote``; a rate is quote units per one base unit."""

    base: str
    quote: str

    def __post_init__(self) -> None:
        for code in (self.base, self.quote):
            if len(code) != 3 or not code.isascii() or not code.isalpha() or not code.isupper():
                raise ValueError("invalid_currency")
        if self.base == self.quote:
            raise ValueError("same_currency_pair")

    @classmethod
    def parse(cls, text: str) -> CurrencyPair:
        base, sep, quote = text.strip().partition("/")
        if not sep:
            raise ValueError("invalid_pair")
        return cls(base.strip(), quote.strip())

    def inverse(self) -> CurrencyPair:
        return CurrencyPair(self.quote, self.base)

    def __str__(self) -> str:
        return f"{self.base}/{self.quote}"


USD_CRC: Final = CurrencyPair("USD", "CRC")


@dataclass(frozen=True, slots=True)
class FxObservation:
    """One stored (or importable) rate observation with its source attribution."""

    pair: CurrencyPair
    rate_date: date
    kind: PriceKind
    rate: Decimal
    source: str
    revision: int = 1
    id: uuid.UUID | None = None
    source_uri: str | None = None

    def __post_init__(self) -> None:
        rate = to_decimal(self.rate)
        if rate <= 0:
            raise MoneyError("rate_not_positive")
        if self.revision < 1:
            raise ValueError("revision_not_positive")
        if not self.source:
            raise ValueError("missing_source")

    @property
    def basis(self) -> RateBasis:
        return basis_of(self.kind)

    @property
    def key(self) -> tuple[CurrencyPair, date, PriceKind, str]:
        return (self.pair, self.rate_date, self.kind, self.source)


@dataclass(frozen=True, slots=True)
class ResolvedRate:
    """A rate usable for ``pair`` on ``as_of``, labeled with where it came from and its age."""

    pair: CurrencyPair | None  # None only for the identity rate
    rate: Decimal  # quote per base of ``pair`` (1 for identity)
    as_of: date
    basis: RateBasis
    derivation: Derivation
    stale_after_days: int
    rate_date: date | None = None
    kind: PriceKind | None = None
    inverted: bool = False
    source_pair: CurrencyPair | None = None  # orientation of the stored observation(s)
    source_rate: Decimal | None = None  # rate in ``source_pair`` orientation (never inverted)
    source: str | None = None
    observation_ids: tuple[uuid.UUID, ...] = ()
    observations: tuple[FxObservation, ...] = field(default=(), repr=False)

    @property
    def age_days(self) -> int:
        return 0 if self.rate_date is None else (self.as_of - self.rate_date).days

    @property
    def freshness(self) -> Freshness:
        return Freshness.STALE if self.age_days > self.stale_after_days else Freshness.FRESH

    @property
    def is_stale(self) -> bool:
        return self.freshness is Freshness.STALE


@dataclass(frozen=True, slots=True)
class FxMissing:
    """No usable rate. Callers must surface this (partial result), never substitute zero."""

    pair: CurrencyPair
    as_of: date
    basis: RateBasis
    reason: MissingReason
    kind: PriceKind | None = None


FxLookup = ResolvedRate | FxMissing


def identity_rate(as_of: date, basis: RateBasis = RateBasis.REFERENCE) -> ResolvedRate:
    return ResolvedRate(
        pair=None,
        rate=Decimal(1),
        as_of=as_of,
        basis=basis,
        derivation=Derivation.IDENTITY,
        stale_after_days=DEFAULT_STALE_AFTER_DAYS,
    )


def latest_revisions(observations: Iterable[FxObservation]) -> list[FxObservation]:
    """Keep only the highest revision of every ``(pair, date, kind, source)``."""
    best: dict[tuple[CurrencyPair, date, PriceKind, str], FxObservation] = {}
    for obs in observations:
        current = best.get(obs.key)
        if current is None or obs.revision > current.revision:
            best[obs.key] = obs
    return list(best.values())


def midpoint(buy: Decimal, sell: Decimal) -> Decimal:
    """Reference midpoint ``(buy + sell) / 2`` at rate precision."""
    total = DECIMAL_CONTEXT.add(to_decimal(buy), to_decimal(sell))
    return quantize_rate(DECIMAL_CONTEXT.divide(total, Decimal(2)))


def inverse_rate(rate: Decimal) -> Decimal:
    """``1 / rate`` at rate precision (a *derived* value: keep the source rate alongside)."""
    rate = to_decimal(rate)
    if rate <= 0:
        raise MoneyError("rate_not_positive")
    return quantize_rate(DECIMAL_CONTEXT.divide(Decimal(1), rate))


@dataclass(frozen=True, slots=True)
class _Candidate:
    source_pair: CurrencyPair
    source: str
    rate: Decimal
    kind: PriceKind | None  # None for a buy/sell midpoint
    derivation: Derivation
    observations: tuple[FxObservation, ...]


#: Published kinds from the most to the least preferred; ``None`` is a buy/sell midpoint.
_PREFERENCE: Final = (PriceKind.REFERENCE, PriceKind.MID, None)


def _kind_rank(candidate: _Candidate) -> int:
    """Position in the preference. An explicitly requested kind has only equal candidates."""
    return _PREFERENCE.index(candidate.kind) if candidate.kind in _PREFERENCE else 0


def _candidates_on_date(
    day_obs: Sequence[FxObservation], kind: PriceKind | None
) -> list[_Candidate]:
    groups: dict[tuple[CurrencyPair, str], dict[PriceKind, FxObservation]] = defaultdict(dict)
    for obs in day_obs:
        groups[(obs.pair, obs.source)][obs.kind] = obs
    found: list[_Candidate] = []
    for (source_pair, source), by_kind in groups.items():
        wanted = (kind,) if kind is not None else (PriceKind.REFERENCE, PriceKind.MID)
        picked = next((by_kind[k] for k in wanted if k in by_kind), None)
        if picked is not None:
            found.append(
                _Candidate(
                    source_pair, source, picked.rate, picked.kind, Derivation.DIRECT, (picked,)
                )
            )
        elif kind is None and PriceKind.BUY in by_kind and PriceKind.SELL in by_kind:
            buy, sell = by_kind[PriceKind.BUY], by_kind[PriceKind.SELL]
            found.append(
                _Candidate(
                    source_pair,
                    source,
                    midpoint(buy.rate, sell.rate),
                    None,
                    Derivation.MIDPOINT,
                    (buy, sell),
                )
            )
    return found


def lookup_rate(
    observations: Iterable[FxObservation],
    pair: CurrencyPair,
    as_of: date,
    *,
    basis: RateBasis = RateBasis.REFERENCE,
    kind: PriceKind | None = None,
    source: str | None = None,
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS,
) -> FxLookup:
    """As-of lookup of one basis for ``pair`` (either stored orientation is usable)."""
    if stale_after_days < 0:
        raise ValueError("stale_after_days_negative")
    if basis is RateBasis.ACTUAL and kind is None:
        kind = PriceKind.ACTUAL
    if kind is not None and basis_of(kind) is not basis:
        raise ValueError("kind_basis_mismatch")
    allowed = kinds_for(basis)
    pairs = (pair, pair.inverse())
    relevant = latest_revisions(
        obs
        for obs in observations
        if obs.pair in pairs and obs.kind in allowed and (source is None or obs.source == source)
    )
    if not relevant:
        return FxMissing(pair, as_of, basis, MissingReason.NO_OBSERVATION, kind)
    past = [obs for obs in relevant if obs.rate_date <= as_of]
    if not past:
        return FxMissing(pair, as_of, basis, MissingReason.ONLY_FUTURE, kind)
    by_date: dict[date, list[FxObservation]] = defaultdict(list)
    for obs in past:
        by_date[obs.rate_date].append(obs)
    for day in sorted(by_date, reverse=True):
        candidates = _candidates_on_date(by_date[day], kind)
        if not candidates:
            continue
        best = min(candidates, key=lambda c: (_kind_rank(c), c.source_pair != pair, c.source))
        inverted = best.source_pair != pair
        ids = tuple(obs.id for obs in best.observations if obs.id is not None)
        return ResolvedRate(
            pair=pair,
            rate=inverse_rate(best.rate) if inverted else best.rate,
            as_of=as_of,
            basis=basis,
            derivation=best.derivation,
            stale_after_days=stale_after_days,
            rate_date=day,
            kind=best.kind,
            inverted=inverted,
            source_pair=best.source_pair,
            source_rate=best.rate,
            source=best.source,
            observation_ids=ids,
            observations=best.observations,
        )
    return FxMissing(pair, as_of, basis, MissingReason.NO_USABLE_OBSERVATION, kind)


def resolve_rate(
    observations: Iterable[FxObservation],
    from_currency: str,
    to_currency: str,
    as_of: date,
    *,
    basis: RateBasis = RateBasis.REFERENCE,
    kind: PriceKind | None = None,
    source: str | None = None,
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS,
) -> FxLookup:
    """Like :func:`lookup_rate` but for a conversion direction; same currency -> identity."""
    if from_currency == to_currency:
        return identity_rate(as_of, basis)
    return lookup_rate(
        observations,
        CurrencyPair(from_currency, to_currency),
        as_of,
        basis=basis,
        kind=kind,
        source=source,
        stale_after_days=stale_after_days,
    )


@dataclass(frozen=True, slots=True)
class ConvertedAmount:
    amount: Decimal  # quantized to MONEY_SCALE
    currency: str
    source_amount: Decimal
    source_currency: str
    rate: ResolvedRate


def convert(
    amount: Decimal, from_currency: str, to_currency: str, rate: FxLookup
) -> ConvertedAmount | FxMissing:
    """Convert ``amount`` with a resolved rate; a missing rate propagates as :class:`FxMissing`.

    ``BASE -> QUOTE`` of the stored pair multiplies, ``QUOTE -> BASE`` divides, same currency
    is factor 1 (whatever ``rate`` is, so a missing rate never blocks an identity conversion).
    """
    value = to_decimal(amount)
    if from_currency == to_currency:
        identity = rate if isinstance(rate, ResolvedRate) and rate.pair is None else None
        return ConvertedAmount(
            quantize_amount(value),
            to_currency,
            value,
            from_currency,
            identity or identity_rate(rate.as_of, rate.basis),
        )
    if isinstance(rate, FxMissing):
        return rate
    if rate.source_pair is None or rate.source_rate is None:
        raise ValueError("rate_pair_mismatch")
    if rate.source_pair == CurrencyPair(from_currency, to_currency):
        raw = DECIMAL_CONTEXT.multiply(value, rate.source_rate)
    elif rate.source_pair == CurrencyPair(to_currency, from_currency):
        raw = DECIMAL_CONTEXT.divide(value, rate.source_rate)
    else:
        raise ValueError("rate_pair_mismatch")
    return ConvertedAmount(quantize_amount(raw), to_currency, value, from_currency, rate)


@dataclass(frozen=True, slots=True)
class ExecutedConversion:
    """A real conversion: what was given up and received, plus fees, in ``pair`` orientation.

    * ``gross_rate`` = quote leg / base leg of the executed amounts (fees excluded).
    * ``effective_rate`` = the realized all-in rate: a fee in the sold currency is added to the
      amount given up, a fee in the bought currency is deducted from the amount received. Fees
      therefore always make the effective rate worse for the owner than the gross rate.
    """

    pair: CurrencyPair
    trade_date: date
    sold_amount: Decimal
    sold_currency: str
    bought_amount: Decimal
    bought_currency: str
    fee_amount: Decimal
    fee_currency: str | None
    gross_rate: Decimal
    effective_rate: Decimal

    @property
    def basis(self) -> RateBasis:
        return RateBasis.ACTUAL

    def as_observation(self, source: str, *, include_fees: bool) -> FxObservation:
        """An ``actual`` observation (gross or fee-inclusive rate, chosen explicitly)."""
        return FxObservation(
            pair=self.pair,
            rate_date=self.trade_date,
            kind=PriceKind.ACTUAL,
            rate=self.effective_rate if include_fees else self.gross_rate,
            source=source,
        )


def executed_conversion(
    *,
    sold_amount: Decimal,
    sold_currency: str,
    bought_amount: Decimal,
    bought_currency: str,
    trade_date: date,
    fee_amount: Decimal = Decimal(0),
    fee_currency: str | None = None,
    pair: CurrencyPair = USD_CRC,
) -> ExecutedConversion:
    """Realized gross and effective rates from both executed amounts (positive) and fees."""
    sold, bought, fee = to_decimal(sold_amount), to_decimal(bought_amount), to_decimal(fee_amount)
    if sold <= 0 or bought <= 0:
        raise MoneyError("amount_not_positive")
    if fee < 0:
        raise MoneyError("fee_negative")
    if {sold_currency, bought_currency} != {pair.base, pair.quote}:
        raise ValueError("currencies_do_not_match_pair")
    if fee and fee_currency not in (sold_currency, bought_currency):
        raise ValueError("fee_currency_not_in_conversion")
    sold_total = sold + fee if fee and fee_currency == sold_currency else sold
    bought_net = bought - fee if fee and fee_currency == bought_currency else bought
    if bought_net <= 0:
        raise MoneyError("fee_exceeds_amount")

    def rate_of(sold_leg: Decimal, bought_leg: Decimal) -> Decimal:
        base_leg, quote_leg = (
            (sold_leg, bought_leg) if sold_currency == pair.base else (bought_leg, sold_leg)
        )
        return quantize_rate(DECIMAL_CONTEXT.divide(quote_leg, base_leg))

    return ExecutedConversion(
        pair=pair,
        trade_date=trade_date,
        sold_amount=sold,
        sold_currency=sold_currency,
        bought_amount=bought,
        bought_currency=bought_currency,
        fee_amount=fee,
        fee_currency=fee_currency if fee else None,
        gross_rate=rate_of(sold, bought),
        effective_rate=rate_of(sold_total, bought_net),
    )
