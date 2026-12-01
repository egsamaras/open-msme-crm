"""Small helpers for wording numbers in sentences people read."""


def count(n: int, singular: str, plural: str | None = None) -> str:
    """`n` with the noun in the right form: "1 day", "18 days", "0 alerts"."""
    return f"{n} {singular if n == 1 else (plural or singular + 's')}"
