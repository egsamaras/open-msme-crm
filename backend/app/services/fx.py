"""Currency conversion for the portfolio view only (SPEC 5).

A small, static, ILLUSTRATIVE table: units of each GCC currency per 1 USD (the pegged rates,
rounded). It is not market data and is never used for a credit figure: everything else in the app
keeps each account in its own currency. Replace it with your bank's own rates.
"""

from decimal import Decimal

from app.services import financial_math as fm

ILLUSTRATIVE_FX_PER_USD: dict[str, Decimal] = {
    "BHD": Decimal("0.376"),
    "SAR": Decimal("3.75"),
    "AED": Decimal("3.6725"),
    "KWD": Decimal("0.307"),
    "OMR": Decimal("0.385"),
    "QAR": Decimal("3.64"),
}

SOURCE = "Illustrative static table (pegged rates, rounded; not market data)"


class UnknownCurrency(ValueError):
    """A currency that is not in the illustrative table."""


def per_usd(currency: str) -> Decimal:
    try:
        return ILLUSTRATIVE_FX_PER_USD[currency.upper()]
    except KeyError:
        raise UnknownCurrency(currency) from None


def convert(amount: Decimal, from_currency: str, to_currency: str) -> Decimal:
    """`amount` in `from_currency` expressed in `to_currency`, 2 decimal places."""
    return fm.convert(amount, per_usd(from_currency), per_usd(to_currency))


def note(currency: str) -> str:
    """The label shown next to any converted total."""
    rates = ", ".join(
        f"{code} {rate}" for code, rate in ILLUSTRATIVE_FX_PER_USD.items() if code != currency
    )
    return (
        f"Amounts in other currencies are converted to {currency} with an illustrative static "
        f"table (units per 1 USD: {currency} {per_usd(currency)}, {rates}). It is not market data."
    )
