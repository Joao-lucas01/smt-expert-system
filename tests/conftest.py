"""Fixtures compartilhadas.

Todo teste roda contra um SQLite em memória novo (autouse), de modo que
nenhum teste toque o PostgreSQL real mesmo que haja DATABASE_URL no .env.
"""

from __future__ import annotations

from io import StringIO

import pytest

from database import connection
from tests.factories import KOHYOUNG_AOI_CSV, SAKI_SPI_CSV


@pytest.fixture(autouse=True)
def sqlite_db():
    engine = connection.configure_engine("sqlite://")
    yield engine
    connection.dispose_engine()


@pytest.fixture
def saki_spi() -> StringIO:
    return StringIO(SAKI_SPI_CSV)


@pytest.fixture
def kohyoung_aoi() -> StringIO:
    return StringIO(KOHYOUNG_AOI_CSV)
