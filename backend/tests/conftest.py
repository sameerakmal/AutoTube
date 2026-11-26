from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config


@pytest.fixture
def database_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'autotube.db'}"


@pytest.fixture
def migrated_database(database_url, monkeypatch):
    monkeypatch.setenv("AUTOTUBE_DATABASE_URL", database_url)
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "head")
    return config
