"""Engine e sessões SQLAlchemy.

O engine é criado sob demanda (lazy) na primeira utilização, o que permite
importar o app sem banco configurado e trocar o banco nos testes via
`configure_engine("sqlite://")`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Optional

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from config import settings
from database.models import Base


class DatabaseNotConfiguredError(RuntimeError):
    """DATABASE_URL ausente fora do ambiente de testes."""


_engine: Optional[Engine] = None
_session_factory: Optional[sessionmaker[Session]] = None


def _enable_sqlite_foreign_keys(dbapi_connection: Any, _record: Any) -> None:
    # SQLite só respeita ON DELETE CASCADE com foreign_keys ligado.
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def build_engine(url: str) -> Engine:
    """Cria um engine com pooling adequado ao Neon serverless.

    `pool_pre_ping` descarta conexões encerradas pelo autosuspend do Neon e
    `pool_recycle=300` renova conexões antes do timeout de ociosidade.
    """
    if not url:
        raise DatabaseNotConfiguredError(
            "DATABASE_URL não configurada. Defina-a no .env (local) ou em "
            "Secrets do Streamlit Cloud apontando para o PostgreSQL (Neon)."
        )

    kwargs: dict[str, Any] = {"pool_pre_ping": True, "pool_recycle": 300}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in url or url in ("sqlite://", "sqlite:///"):
            # Um único banco em memória compartilhado por todas as sessões.
            kwargs["poolclass"] = StaticPool
    else:
        kwargs.update(pool_size=5, max_overflow=5, connect_args={"connect_timeout": 10})

    engine = create_engine(url, **kwargs)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _enable_sqlite_foreign_keys)
    return engine


def init_db(engine: Engine) -> None:
    """Cria as tabelas ausentes (idempotente)."""
    Base.metadata.create_all(engine)


def configure_engine(url: Optional[str] = None) -> Engine:
    """(Re)configura o engine global e garante o schema. Usado por testes e
    pelo bootstrap do app."""
    global _engine, _session_factory
    dispose_engine()
    _engine = build_engine(url if url is not None else settings.DATABASE_URL)
    init_db(_engine)
    _session_factory = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None


def get_engine() -> Engine:
    if _engine is None:
        return configure_engine()
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    if _session_factory is None:
        configure_engine()
    assert _session_factory is not None
    return _session_factory


@contextmanager
def session_scope() -> Iterator[Session]:
    """Unidade de trabalho transacional: commit no sucesso, rollback no erro."""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
