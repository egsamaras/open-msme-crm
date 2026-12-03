import pytest
from pydantic import ValidationError

from app.core.config import _DEV_SECRET, Settings


def test_blank_jwt_secret_falls_back_to_dev_default() -> None:
    assert Settings(jwt_secret="", _env_file=None).jwt_secret == _DEV_SECRET  # type: ignore[call-arg]


@pytest.mark.parametrize("secret", ["", "short"])
def test_production_refuses_weak_secret(secret: str) -> None:
    with pytest.raises(ValidationError):
        Settings(environment="production", jwt_secret=secret, _env_file=None)  # type: ignore[call-arg]


def test_production_accepts_strong_secret() -> None:
    s = Settings(environment="production", jwt_secret="x" * 40, _env_file=None)  # type: ignore[call-arg]
    assert not s.is_dev


@pytest.fixture
def no_db_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # conftest points both URLs at the test database through the environment.
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("CHECKPOINT_DATABASE_URL", raising=False)


@pytest.mark.usefixtures("no_db_env")
def test_checkpoint_url_defaults_to_the_app_database_in_plain_form() -> None:
    s = Settings(  # type: ignore[call-arg]
        database_url="postgresql+asyncpg://u:p@db.example:5432/crm_x?ssl=require",
        _env_file=None,
    )
    assert s.checkpoint_database_url == "postgresql://u:p@db.example:5432/crm_x?sslmode=require"


@pytest.mark.usefixtures("no_db_env")
def test_derived_checkpoint_url_drops_asyncpg_only_parameters() -> None:
    s = Settings(  # type: ignore[call-arg]
        database_url=(
            "postgresql+asyncpg://u:p@db.example/crm"
            "?prepared_statement_cache_size=0&command_timeout=30&ssl=require"
        ),
        _env_file=None,
    )
    assert s.checkpoint_database_url == "postgresql://u:p@db.example/crm?sslmode=require"


@pytest.mark.usefixtures("no_db_env")
@pytest.mark.parametrize("blank", ["", "  "])
def test_blank_checkpoint_url_is_derived_too(blank: str) -> None:
    s = Settings(  # type: ignore[call-arg]
        database_url="postgresql+asyncpg://u:p@db.example/crm",
        checkpoint_database_url=blank,
        _env_file=None,
    )
    assert s.checkpoint_database_url == "postgresql://u:p@db.example/crm"


def test_explicit_checkpoint_url_wins() -> None:
    s = Settings(  # type: ignore[call-arg]
        database_url="postgresql+asyncpg://u:p@db.example/crm",
        checkpoint_database_url="postgresql://other:q@cp.example:6543/checkpoints",
        _env_file=None,
    )
    assert s.checkpoint_database_url == "postgresql://other:q@cp.example:6543/checkpoints"


@pytest.mark.usefixtures("no_db_env")
def test_dev_defaults_give_the_local_checkpoint_url() -> None:
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.checkpoint_database_url == "postgresql://crm:crm@localhost:5432/crm"


@pytest.mark.usefixtures("no_db_env")
def test_unparseable_database_url_is_named_without_its_value() -> None:
    with pytest.raises(ValidationError) as e:
        Settings(database_url="not a url secret-pass", _env_file=None)  # type: ignore[call-arg]
    assert "DATABASE_URL" in str(e.value)
    assert "secret-pass" not in str(e.value)
