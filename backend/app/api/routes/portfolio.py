"""Portfolio exposure and concentration (SPEC 5). Every role; each sees only its own accounts."""

from fastapi import APIRouter, HTTPException, status

from app.api.deps import CurrentUser, SessionDep
from app.core.config import get_settings
from app.schemas.crm import PortfolioOut
from app.services import fx, portfolio

router = APIRouter(tags=["portfolio"])


@router.get("/api/portfolio", response_model=PortfolioOut)
async def get_portfolio(session: SessionDep, user: CurrentUser) -> PortfolioOut:
    """Sanctioned limits, drawn amounts and headroom on the accounts you can see, by industry,
    country, product, Islamic or conventional, risk rating band, RM (not for RMs) and credit watch;
    the ten largest accounts; and shares above PORTFOLIO_SEGMENT_LIMIT_PCT (industry, country,
    product) or PORTFOLIO_OBLIGOR_LIMIT_PCT (one account). Converted to DEFAULT_CURRENCY with an
    illustrative static FX table. Descriptive only."""
    s = get_settings()
    try:
        return await portfolio.overview(
            session,
            user,
            currency=s.default_currency,
            segment_limit_pct=s.portfolio_segment_limit_pct,
            obligor_limit_pct=s.portfolio_obligor_limit_pct,
        )
    except fx.UnknownCurrency:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"DEFAULT_CURRENCY {s.default_currency} is not in the illustrative FX table",
        ) from None
