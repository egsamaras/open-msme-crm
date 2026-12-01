import pytest

from app.services.wording import count


@pytest.mark.parametrize(
    ("n", "singular", "plural", "text"),
    [
        (0, "alert", None, "0 alerts"),
        (1, "alert", None, "1 alert"),
        (2, "document gap", None, "2 document gaps"),
        (1, "day", None, "1 day"),
        (3, "child", "children", "3 children"),
        (1, "child", "children", "1 child"),
    ],
)
def test_count_puts_the_noun_in_the_right_form(
    n: int, singular: str, plural: str | None, text: str
) -> None:
    assert count(n, singular, plural) == text
