"""Control-plane database wrapper isolated from source metadata DBs."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker

from .control_models import ControlBase
from .database import create_metadata_engine


class ControlDatabase:
    """Owns the engine and session factory for RAD-SDB's central control DB."""

    def __init__(self, db_url: str | URL) -> None:
        parsed = db_url if isinstance(db_url, URL) else make_url(db_url)
        self.db_url = parsed.render_as_string(hide_password=True)
        self.raw_url = db_url
        self.engine = create_metadata_engine(db_url)
        self._session_factory = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False, class_=Session
        )

    def create_schema(self) -> None:
        """Create control tables idempotently (dev/tests; production uses Alembic)."""
        ControlBase.metadata.create_all(self.engine)

    @contextmanager
    def session(self) -> Generator[Session, None, None]:
        sess = self._session_factory()
        try:
            yield sess
            sess.commit()
        except Exception:
            sess.rollback()
            raise
        finally:
            sess.close()

    def dispose(self) -> None:
        self.engine.dispose()
