"""What the public research routers share: CIK parsing and the SEC and FRED clients.

No authentication or private data here (``tests/unit/test_research_boundary.py``).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Annotated

from fastapi import Depends, Path

from app.core.deps import AppSettings, SessionFactory
from app.core.errors import AppError
from app.research.edgar.cik import InvalidCikError, normalize_cik
from app.research.edgar.client import (
    EdgarClient,
    EdgarConfigError,
    EdgarError,
    EdgarUnavailableError,
    build_edgar_client,
)
from app.research.fred.client import FredClient, FredDisabledError, FredError, build_fred_client

CikPath = Annotated[
    str, Path(min_length=1, max_length=13, description="CIK (zero-padding optional)")
]


def parse_cik(value: str) -> str:
    try:
        return normalize_cik(value)
    except InvalidCikError:
        raise AppError("invalid_cik", "The CIK is invalid.", status_code=422, field="cik") from None


def get_edgar_client_factory(
    settings: AppSettings, factory: SessionFactory
) -> Callable[[], EdgarClient]:
    """Builds the SEC client, or answers 503 without a User-Agent.

    Every route gets its client from here, so this is the one dependency to override in tests.
    """

    def build() -> EdgarClient:
        try:
            return build_edgar_client(settings, factory)
        except EdgarConfigError:
            raise AppError(
                "sec_user_agent_missing",
                "Set WI_SEC_USER_AGENT (descriptive name with a contact e-mail) to fetch SEC data.",
                status_code=503,
            ) from None

    return build


#: For a route that needs SEC only for some requests: nothing is built (or refused) until called.
EdgarFactory = Annotated[Callable[[], EdgarClient], Depends(get_edgar_client_factory)]


def get_edgar_client(build: EdgarFactory) -> Iterator[EdgarClient]:
    with build() as client:
        yield client


Edgar = Annotated[EdgarClient, Depends(get_edgar_client)]


def edgar_error(exc: EdgarError) -> AppError:
    if isinstance(exc, EdgarUnavailableError):
        return AppError(exc.code, "SEC is unavailable; try again later.", status_code=503)
    return AppError(exc.code, "SEC returned an unexpected response.", status_code=502)


def fred_error(exc: FredError) -> AppError:
    return AppError(exc.code, exc.message, status_code=exc.status_code)


def get_fred_client(settings: AppSettings) -> Iterator[FredClient]:
    """A FRED client using the configured key; 503 ``fred_disabled`` when no key is set."""
    try:
        with build_fred_client(settings) as client:
            yield client
    except FredDisabledError as exc:
        raise fred_error(exc) from None


Fred = Annotated[FredClient, Depends(get_fred_client)]
