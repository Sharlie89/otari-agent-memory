"""The revision that lets an organization own memory providers, on SQLite.

It rebuilds ``memory_providers``, which two settings tables point at, to drop the unique name and add a foreign key,
so each case seeds rows at the revision before, upgrades with foreign keys enforced, and reads them back. Then it
checks what the new indexes and check refuse, and that the downgrade takes the organizations' rows out first.
"""

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from _alembic_support import parent_of
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.exc import IntegrityError

_ALEMBIC_DIR = Path(__file__).resolve().parents[2] / "alembic"
_REVISION = "e8a1c3f5b7d9"


@pytest.fixture
def enforcing_foreign_keys() -> Iterator[None]:
    """Every engine opened while this is active enforces foreign keys."""

    @event.listens_for(Engine, "connect")
    def _enforce(dbapi_connection: Any, _: Any) -> None:  # noqa: ANN401
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    try:
        yield
    finally:
        event.remove(Engine, "connect", _enforce)


def _config(url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", str(_ALEMBIC_DIR))
    config.set_main_option("sqlalchemy.url", url)
    config.attributes["configure_logger"] = False
    return config


@pytest.fixture
def before(tmp_path: Path) -> Iterator[tuple[Config, Engine]]:
    """A SQLite database at the revision before this one."""
    url = f"sqlite:///{tmp_path / 'providers.db'}"
    config = _config(url)
    command.upgrade(config, parent_of(_REVISION, alembic_dir=_ALEMBIC_DIR))
    engine = create_engine(url)
    try:
        yield config, engine
    finally:
        engine.dispose()


def _organization(engine: Engine) -> str:
    organization_id = uuid.uuid4().hex
    slug = f"org-{organization_id[:8]}"
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO organization (id, name, slug) VALUES (:id, :name, :slug)"),
            {"id": organization_id, "name": slug.title(), "slug": slug},
        )
    return organization_id


def _provider(engine: Engine, name: str, *, organization_id: str | None = None, default: bool = False) -> str:
    provider_id = uuid.uuid4().hex
    owner = ", organization_id" if organization_id is not None else ""
    owner_value = ", :organization_id" if organization_id is not None else ""
    with engine.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO memory_providers (id, name, type, routing_locality, is_default{owner}) "  # noqa: S608
                f"VALUES (:id, :name, 'otari-protocol', 'cloud', :default{owner_value})"
            ),
            {"id": provider_id, "name": name, "default": default, "organization_id": organization_id},
        )
    return provider_id


def _choose(engine: Engine, organization_id: str, provider_id: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO memory_organization_settings (organization_id, provider_mode, provider_id) "
                "VALUES (:organization_id, 'external', :provider_id)"
            ),
            {"organization_id": organization_id, "provider_id": provider_id},
        )


def _count(engine: Engine, sql: str, **params: Any) -> int:  # noqa: ANN401
    with engine.connect() as connection:
        return int(connection.execute(text(sql), params).scalar_one())


def test_upgrading_keeps_the_deployments_providers_and_the_choices_of_them(
    enforcing_foreign_keys: None, before: tuple[Config, Engine]
) -> None:
    config, engine = before
    organization_id = _organization(engine)
    provider_id = _provider(engine, "reference", default=True)
    _choose(engine, organization_id, provider_id)

    command.upgrade(config, _REVISION)

    assert _count(engine, "SELECT COUNT(*) FROM memory_providers WHERE organization_id IS NULL") == 1
    assert _count(engine, "SELECT COUNT(*) FROM memory_organization_settings WHERE provider_id = :id", id=provider_id)
    assert _count(engine, "SELECT COUNT(*) FROM memory_providers WHERE is_default") == 1


def test_a_name_is_unique_per_owner_and_an_organizations_provider_is_never_the_default(
    before: tuple[Config, Engine],
) -> None:
    config, engine = before
    command.upgrade(config, _REVISION)
    acme, globex = _organization(engine), _organization(engine)
    _provider(engine, "memory")
    _provider(engine, "memory", organization_id=acme)
    _provider(engine, "memory", organization_id=globex)

    with pytest.raises(IntegrityError, match=r"memory_providers\.name"):
        _provider(engine, "memory")
    with pytest.raises(IntegrityError, match=r"memory_providers\.name"):
        _provider(engine, "memory", organization_id=acme)
    with pytest.raises(IntegrityError, match="check_memory_providers_owned_not_default"):
        _provider(engine, "other", organization_id=acme, default=True)


def test_downgrading_sends_the_levels_that_chose_an_organizations_provider_back_to_inheriting(
    enforcing_foreign_keys: None, before: tuple[Config, Engine]
) -> None:
    config, engine = before
    command.upgrade(config, _REVISION)
    organization_id = _organization(engine)
    deployments = _provider(engine, "memory")
    owned = _provider(engine, "memory", organization_id=organization_id)
    _choose(engine, organization_id, owned)

    command.downgrade(config, parent_of(_REVISION, alembic_dir=_ALEMBIC_DIR))

    assert _count(engine, "SELECT COUNT(*) FROM memory_providers") == 1
    assert _count(engine, "SELECT COUNT(*) FROM memory_providers WHERE id = :id", id=deployments) == 1
    assert _count(
        engine,
        "SELECT COUNT(*) FROM memory_organization_settings WHERE provider_mode = 'inherit' AND provider_id IS NULL",
    )
    with pytest.raises(IntegrityError):
        _provider(engine, "memory")
    command.upgrade(config, _REVISION)
